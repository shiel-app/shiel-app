"""Inference engines already installed on this computer: find them, check them, and decide whether Shiel can use them.

Shiel normally downloads its own llama.cpp (and the other engines) into <app dir>/bin and <app dir>/engines.
Many people already have one: a llama.cpp built in ~/llama.cpp, a Homebrew install, a Radiance under /opt. This
module finds those, runs the few harmless commands that tell what they are, and hands setup_plan / setup_apply a
list of `found` engines to use in place of a download.

What runs (always with a timeout, never anything that loads a model or serves):
  llama-server  --version, --list-devices, --help   (build number, GPU backends, flags it accepts)
  radiance      --version / --help, then `--config F --check` on a YAML Shiel writes (the file Shiel would use)
  Strata        nothing: it is reported, not run (see probe_strata)

An engine record is {id, name, family, backend, path, dir, version, build, ok, reason, note, source: "found", ...}.
`ok` means Shiel can start it as is: it runs, it is new enough for the flags Shiel passes, and its device list
shows a backend this computer needs (assess_for_host). `reason` says why not, in a plain sentence.

Rules this module keeps:
  - Anything inside Shiel's own folders (<app dir>/engines, <app dir>/bin) is Shiel's, not "found".
  - Duplicates (symlinks, PATH entries that resolve to the same file) are listed once, by real path.
  - A found engine is never modified, updated, moved or deleted. Shiel writes its own files (the YAML it feeds
    Radiance, work folders) only under <app dir>/engines/<id>/, never next to the found binary.
  - The newest-build floor lives in catalog.json: llama_cpp.min_external_build.

Also here: own_llama_status / update_own_llama, which update only the llama.cpp Shiel installed itself
(download, check it runs, swap, keep the previous copy for rollback, roll back on a failed check).

Standard library only.
"""
import glob
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from concurrent.futures import ThreadPoolExecutor

import hostos

# The newest-build floor when catalog.json has none. See llama_cpp.min_external_build_note there for the reasoning.
DEFAULT_MIN_BUILD = 12977

RUN_TIMEOUT = 20          # seconds for one command
MAX_LLAMA = 12            # at most this many llama.cpp copies are examined
MAX_RADIANCE = 4
MAX_STRATA = 4
_MAX_CMD_CHARS = 200_000

BACKEND_LABEL = {
    "cpu": "the processor", "cuda": "an NVIDIA graphics card (CUDA)", "rocm": "an AMD graphics card (ROCm)",
    "vulkan": "Vulkan", "metal": "Apple's graphics (Metal)", "sycl": "Intel graphics (SYCL)",
}
BACKEND_SHORT = {"cpu": "CPU", "cuda": "CUDA", "rocm": "ROCm", "vulkan": "Vulkan", "metal": "Metal", "sycl": "SYCL"}
_BACKEND_RANK = ("cuda", "rocm", "vulkan", "metal", "sycl")   # which backend names a build that lists several

# `llama-server --list-devices` lines: "  Vulkan0: AMD Radeon (96000 MiB, 95000 MiB free)", "  MTL0: Apple M1 Max (...)"
_DEVICE_RE = re.compile(
    r"^\s*(Vulkan|ROCm|HIP|CUDA|MTL|Metal|SYCL|BLAS|CPU|RPC|OpenCL|CANN|MUSA|WebGPU)(\d*)\s*:\s*(.*?)\s*$", re.I | re.M)
_MEM_RE = re.compile(r"\((\d+)\s*MiB,\s*(\d+)\s*MiB free\)\s*$")
_KIND = {"vulkan": "vulkan", "rocm": "rocm", "hip": "rocm", "cuda": "cuda", "mtl": "metal", "metal": "metal",
         "sycl": "sycl", "blas": "cpu", "cpu": "cpu"}

# The flags Shiel passes llama-server (engine_bench.engine_launch_spec, setup_apply.llama_server_args), each with
# the text that proves the build's --help knows it. --spec-type is not here: setup_apply.llama_spec_type asks.
REQUIRED_FLAGS = (
    ("--jinja", "--jinja"),
    ("--api-key-file", "--api-key-file"),
    ("--alias", "--alias"),
    ("--list-devices", "--list-devices"),
    ("--n-cpu-moe", "--n-cpu-moe"),
    ("--mmproj", "--mmproj"),
    ("--lora-scaled", "--lora-scaled"),
)


# ------------------------------------------------------------------ small helpers

def short_path(path, home=None):
    """`path` with the home folder written as ~, for sentences the user reads."""
    h = os.path.expanduser(home or "~")
    p = str(path or "")
    if h and h != "/" and (p == h or p.startswith(h.rstrip(os.sep) + os.sep)):
        return "~" + p[len(h.rstrip(os.sep)):]
    return p


def _exe_name(name):
    return name + ".exe" if sys.platform == "win32" else name


def _is_exe(path):
    return bool(path) and os.path.isfile(path) and (sys.platform == "win32" or os.access(path, os.X_OK))


def _real(path):
    try:
        return os.path.realpath(path)
    except OSError:
        return os.path.abspath(path)


def _inside(path, folder):
    """True when `path` is `folder` or below it (real paths, so a symlink can't hide a Shiel folder)."""
    if not folder:
        return False
    p, f = _real(path), _real(folder)
    return p == f or p.startswith(f.rstrip(os.sep) + os.sep)


def found_id(family, path):
    """Stable id for a found engine: the same file keeps the same id across scans, so a choice survives."""
    return f"found-{family}-{hashlib.sha1(_real(path).encode('utf-8', 'replace')).hexdigest()[:8]}"


def is_found(meta):
    return isinstance(meta, dict) and meta.get("source") == "found"


def min_external_build(catalog=None):
    try:
        return int(((catalog or {}).get("llama_cpp") or {}).get("min_external_build") or DEFAULT_MIN_BUILD)
    except (TypeError, ValueError):
        return DEFAULT_MIN_BUILD


def _run(run_cmd, argv, env=None, timeout=RUN_TIMEOUT):
    """(returncode, stdout+stderr) of a short command, or (None, reason) when it can't run or hangs."""
    try:
        r = run_cmd(argv, capture_output=True, text=True, errors="replace", check=False, timeout=timeout, env=env)
    except subprocess.TimeoutExpired:
        return None, f"it did not answer within {timeout} s"
    except OSError as e:
        return None, str(e) or type(e).__name__
    except subprocess.SubprocessError as e:
        return None, str(e) or type(e).__name__
    out = f"{getattr(r, 'stdout', '') or ''}\n{getattr(r, 'stderr', '') or ''}"
    if not isinstance(out, str):
        out = ""
    return getattr(r, "returncode", 0), out[:_MAX_CMD_CHARS]


def _lib_env(exe, base_env=None):
    """The environment a found engine starts with: its own folder (and lib/) first on the library path, so a build
    tree whose libggml*.so sits beside the binary starts the same here as from a shell."""
    env = dict(base_env if base_env is not None else os.environ)
    if sys.platform.startswith("linux"):
        d = os.path.dirname(os.path.abspath(exe))
        dirs = [d] + [p for p in (os.path.join(d, "lib"), os.path.join(os.path.dirname(d), "lib")) if os.path.isdir(p)]
        dirs += [x for x in env.get("LD_LIBRARY_PATH", "").split(os.pathsep) if x]
        seen, out = set(), []
        for x in dirs:
            if x not in seen:
                seen.add(x)
                out.append(x)
        env["LD_LIBRARY_PATH"] = os.pathsep.join(out)
    return env


def lib_dirs_for(exe):
    """Folders Shiel adds to the library path when it starts a found engine (engine_launch_spec reads `lib_dirs`)."""
    d = os.path.dirname(os.path.abspath(exe))
    return [d] + [p for p in (os.path.join(d, "lib"), os.path.join(os.path.dirname(d), "lib")) if os.path.isdir(p)]


def _missing_library(text):
    low = (text or "").lower()
    return ("error while loading shared libraries" in low or "cannot open shared object" in low
            or ("library not loaded" in low and "dyld" in low) or (".dll" in low and "was not found" in low))


# ------------------------------------------------------------------ parsing what the commands print

def parse_llama_version(text):
    """{"version", "build", "commit"} from `llama-server --version`.

    New builds print `version: 1.1.1-dev (build 13043, commit 6606b17dd)`; older ones `version: 4567 (abc1234)`."""
    t = text or ""
    out = {"version": "", "build": None, "commit": ""}
    m = re.search(r"version:\s*([^\s(]+)\s*\(\s*build\s+(\d+)(?:\s*,\s*commit\s+([0-9a-f]+))?", t, re.I)
    if m:
        out.update(version=m.group(1), build=int(m.group(2)), commit=m.group(3) or "")
        return out
    m = re.search(r"version:\s*(\d+)\s*\(([0-9a-f]+)\)", t, re.I)
    if m:
        out.update(version=m.group(1), build=int(m.group(1)), commit=m.group(2))
        return out
    m = re.search(r"\bbuild\s+(\d{3,6})\b", t, re.I) or re.search(r"\bb(\d{4,6})\b", t)
    if m:
        out["build"] = int(m.group(1))
        out["version"] = f"b{m.group(1)}"
    return out


def parse_devices(text):
    """[{"kind": "vulkan", "id": "Vulkan0", "name", "total_mib", "free_mib"}] from `--list-devices`.
    `(none)` and the header line give []. CPU-side helpers (BLAS, CPU) are listed with kind "cpu"."""
    devs = []
    for m in _DEVICE_RE.finditer(text or ""):
        label, idx, rest = m.group(1), m.group(2), m.group(3)
        kind = _KIND.get(label.lower())
        if not kind:
            continue          # RPC, OpenCL...: not something Shiel starts
        mem = _MEM_RE.search(rest)
        name = _MEM_RE.sub("", rest).strip()
        devs.append({"kind": kind, "id": f"{label}{idx}", "name": name,
                     "total_mib": int(mem.group(1)) if mem else 0, "free_mib": int(mem.group(2)) if mem else 0})
    return devs


def backend_from_devices(devs):
    """The backend a build runs on: the best accelerator it lists, else "cpu"."""
    kinds = {d["kind"] for d in devs or []}
    for k in _BACKEND_RANK:
        if k in kinds:
            return k
    return "cpu"


def missing_flags(help_text):
    """Names of the flags Shiel passes that this build's --help doesn't list (including `-fa on`)."""
    h = help_text or ""
    out = [flag for flag, needle in REQUIRED_FLAGS if needle not in h]
    # `-fa on` needs the value form of --flash-attn ([on|off|auto]); a bare switch build would reject "on".
    if not re.search(r"--flash-attn\s*\[[^\]]*\bon\b", h):
        out.append("-fa on")
    return out


# ------------------------------------------------------------------ probing one engine

def _record(family, path, **kw):
    rec = {"id": found_id(family, path), "family": family, "name": "", "backend": "", "path": os.path.abspath(path),
           "dir": os.path.dirname(os.path.abspath(path)), "realpath": _real(path), "version": "", "build": None,
           "commit": "", "devices": [], "ok": False, "reason": "", "note": "", "source": "found"}
    rec.update(kw)
    return rec


def _short_err(text, n=160):
    lines = [ln.strip() for ln in (text or "").splitlines() if ln.strip()]
    return (lines[-1] if lines else "")[:n]


def probe_llama(path, catalog=None, run_cmd=subprocess.run, home=None):
    """Run --version, --list-devices and --help on a llama-server and decide if Shiel can start it as is."""
    rec = _record("llama", path)
    env = _lib_env(path)
    rc, out = _run(run_cmd, [path, "--version"], env)
    if rc is None or (rc != 0 and not parse_llama_version(out)["build"]):
        why = _short_err(out) if rc is not None else out
        rec["name"] = "llama.cpp"
        rec["reason"] = ("It needs a system library this computer doesn't have." if _missing_library(out)
                         else f"It didn't start ({why or 'no output'}).")
        rec["backend"] = "cpu"
        return finish_note(rec, home)
    ver = parse_llama_version(out)
    rec.update(version=ver["version"], build=ver["build"], commit=ver["commit"])
    rc, dev_out = _run(run_cmd, [path, "--list-devices"], env)
    devs = parse_devices(dev_out) if rc is not None else []
    rec["devices"] = devs
    rec["backend"] = backend_from_devices(devs)
    rec["name"] = f"llama.cpp, {BACKEND_SHORT[rec['backend']]}"
    if rc is None or (rc != 0 and not devs and "available devices" not in dev_out.lower()):
        # a build too old to know --list-devices exits with "invalid argument"
        rec["reason"] = "It can't list its graphics devices (--list-devices), so it is too old for Shiel."
        return finish_note(rec, home)
    need = min_external_build(catalog)
    if rec["build"] is None:
        rec["reason"] = "Shiel couldn't read this llama.cpp's build number."
        return finish_note(rec, home)
    if rec["build"] < need:
        rec["reason"] = f"Shiel needs build {need} or newer."
        return finish_note(rec, home)
    rc, help_out = _run(run_cmd, [path, "--help"], env)
    if rc is not None:
        missing = missing_flags(help_out)
        if missing:
            rec["reason"] = "It doesn't support " + ", ".join(missing) + ", which Shiel uses."
            return finish_note(rec, home)
    rec["ok"] = True
    return finish_note(rec, home)


def _radiance_version(text):
    m = re.search(r"\bradiance\b[^\n\d]*v?(\d+\.\d+(?:\.\d+)?[\w.+-]*)", text or "", re.I) \
        or re.search(r"\bversion[:\s]+v?(\d+\.\d+(?:\.\d+)?[\w.+-]*)", text or "", re.I)
    return m.group(1) if m else ""


def probe_radiance(path, catalog=None, run_cmd=subprocess.run, home=None, work_dir=None):
    """Check a Radiance binary by asking it to validate the YAML Shiel would give it (`--config F --check`).
    The YAML and a stand-in model file go in a scratch folder, never beside the binary."""
    rec = _record("radiance", path, name="Radiance", backend="rocm")
    env = _lib_env(path)
    rc, out = _run(run_cmd, [path, "--version"], env)
    rc_h, help_out = _run(run_cmd, [path, "--help"], env)
    if rc is None and rc_h is None:
        rec["reason"] = f"It didn't start ({out})."
        return finish_note(rec, home)
    if _missing_library(f"{out}\n{help_out}"):
        rec["reason"] = "It needs a system library this computer doesn't have."
        return finish_note(rec, home)
    rec["version"] = (_radiance_version(out) if rc == 0 else "") or _radiance_version(help_out)
    if "vulkan" in (help_out or "").lower():
        rec["vulkan"] = True
    scratch = tempfile.mkdtemp(prefix="shiel-radiance-check-", dir=work_dir) if work_dir else tempfile.mkdtemp(prefix="shiel-radiance-check-")
    try:
        model = os.path.join(scratch, "check.rad")
        with open(model, "wb"):
            pass
        yaml_path = os.path.join(scratch, "radiance_check.yaml")
        try:
            import engine_bench   # noqa: PLC0415 - engine_bench imports setup_plan; keep this module light
            engine_bench._write_radiance_yaml(yaml_path, "shiel-check", model, "127.0.0.1", 18099, 4096, 1, backend="rocm")
        except Exception as e:  # noqa: BLE001
            rec["reason"] = f"Shiel couldn't write its check file ({e})."
            return finish_note(rec, home)
        rc, chk = _run(run_cmd, [path, "--config", yaml_path, "--check"], env)
        if rc != 0:
            rec["reason"] = ("It needs a system library this computer doesn't have." if _missing_library(chk)
                             else "It rejected the settings Shiel gives it" + (f" ({_short_err(chk)})." if rc is not None and _short_err(chk) else "."))
            return finish_note(rec, home)
        rec["ok"] = True
        return finish_note(rec, home)
    finally:
        shutil.rmtree(scratch, ignore_errors=True)


def probe_strata(path, home=None):
    """Strata is reported but never used, and never run. Shiel starts Strata with a native model pack it made for
    that exact engine build (engine_bench.install_engine / engine_launch_spec: `--pack`, `--max-context`,
    `--parallel`, `--ple-gguf`...). The desktop app's engine is that app's own, and a loose binary can't be checked
    without loading a model, so Shiel installs its own Strata when it wants one."""
    rec = _record("strata", path, name="Strata", backend="cuda")
    if str(path).endswith(".app") or ".app" + os.sep in str(path):
        rec["reason"] = "This is the Strata desktop app. Shiel can't drive the app's own copy of the engine."
    else:
        rec["reason"] = "Shiel starts Strata with model files it prepares for its own copy, so it can't use this one."
    return finish_note(rec, home)


def finish_note(rec, home=None):
    """Fill rec["note"]: the one sentence the install log and the details show about this engine."""
    label = {"llama": "llama.cpp", "radiance": "Radiance", "strata": "Strata"}.get(rec["family"], rec["family"])
    if rec["ok"]:
        build = f", build {rec['build']}" if rec.get("build") else ""
        rec["note"] = f"Uses the {label} already on this computer ({short_path(rec['dir'], home)}{build})."
        rec["reason"] = ""
        return rec
    ver = f" build {rec['build']}" if rec.get("build") else (f" {rec['version']}" if rec.get("version") else "")
    why = (rec.get("reason") or "it can't be used").strip().rstrip(".")
    if why[:1].isupper() and not why.startswith("Shiel"):
        why = why[0].lower() + why[1:]
    rec["note"] = f"Found {label}{ver} at {short_path(rec['path'], home)}; {why}, so Shiel uses its own copy."
    return rec


# ------------------------------------------------------------------ discovery

def _glob(patterns, limit=60):
    out, seen = [], set()
    for pat in patterns:
        try:
            hits = sorted(glob.glob(pat))
        except OSError:
            continue
        for h in hits:
            if h not in seen:
                seen.add(h)
                out.append(h)
                if len(out) >= limit:
                    return out
    return out


def _bin_dirs(home, environ):
    """Folders any of these tools might live in, for every OS, in the order they should be tried."""
    local = environ.get("LOCALAPPDATA") or os.path.join(home, "AppData", "Local")
    return list(hostos.tool_dirs()) + [
        os.path.join(home, ".local", "bin"), "/usr/local/bin", "/opt/homebrew/bin", "/usr/local/opt/llama.cpp/bin",
        "/usr/bin", "/home/linuxbrew/.linuxbrew/bin",
        os.path.join(local, "Programs", "llama.cpp"), "C:\\llama.cpp", os.path.join(home, "llama.cpp", "build", "bin", "Release"),
    ]


def discover_llama(home, environ=None, which=shutil.which):
    environ = environ if environ is not None else os.environ
    name = _exe_name("llama-server")
    cands = []
    w = which("llama-server")
    if w:
        cands.append(w)
    dirs = _glob([
        os.path.join(home, "llama.cpp", "build*", "bin"),
        os.path.join(home, "llama.cpp", "build*", "bin", "Release"),
        os.path.join(home, "llama.cpp", "bin"),
        os.path.join(home, "llama.cpp"),
        "/opt/llama.cpp/bin", "/opt/llama.cpp/*/bin", "/opt/llama.cpp/*/*/bin", "/opt/llama.cpp",
        os.path.join(home, ".local", "share", "llama.cpp", "*"),
        os.path.join(home, ".local", "share", "llama.cpp", "*", "bin"),
    ])
    for d in dirs + _bin_dirs(home, environ):
        p = os.path.join(d, name)
        if _is_exe(p):
            cands.append(p)
    return cands


def discover_radiance(home, app_dir=None, environ=None, which=shutil.which):
    environ = environ if environ is not None else os.environ
    name = _exe_name("radiance")
    cands = []
    w = which("radiance")
    if w:
        cands.append(w)
    dirs = _glob([
        "/opt/radiance/bin", "/opt/radiance", "/opt/radiance/*/bin",
        os.path.join(home, "radiance*", "build*", "bin"), os.path.join(home, "radiance*", "bin"),
        os.path.join(home, "radiance*"),
    ])
    # a native copy another Shiel checkout installed: <other app dir>/engines/radiance*/ (the folder has server.py)
    for share in (os.path.join(home, ".local", "share"), os.path.join(home, "Library", "Application Support")):
        for eng in _glob([os.path.join(share, "*", "engines", "radiance*"), os.path.join(share, "*", "engines", "radiance*", "bin")]):
            other_app = eng.split(os.sep + "engines" + os.sep)[0]
            if os.path.isfile(os.path.join(other_app, "server.py")) and not (app_dir and _real(other_app) == _real(app_dir)):
                dirs.append(eng)
    for d in dirs + _bin_dirs(home, environ):
        p = os.path.join(d, name)
        if _is_exe(p):
            cands.append(p)
    return cands


def discover_strata(home, environ=None, which=shutil.which):
    environ = environ if environ is not None else os.environ
    cands = []
    for n in ("strata", "strata-server"):
        w = which(n)
        if w:
            cands.append(w)
    for app in _glob(["/Applications/Strata.app", os.path.join(home, "Applications", "Strata.app")]):
        cands.append(app)
    dirs = _glob(["/opt/strata*", "/opt/strata*/bin", os.path.join(home, "strata*"), os.path.join(home, "strata*", "bin"),
                  os.path.join(home, ".local", "share", "[Ss]trata*"), os.path.join(home, ".local", "share", "[Ss]trata*", "bin")])
    for d in dirs + [os.path.join(home, ".local", "bin")]:
        for n in ("strata", "strata-server"):
            p = os.path.join(d, _exe_name(n))
            if _is_exe(p):
                cands.append(p)
    return cands


def _dedupe(paths, own_dirs, limit):
    seen, out = set(), []
    for p in paths:
        r = _real(p)
        if r in seen or any(_inside(p, d) for d in own_dirs):
            continue
        seen.add(r)
        out.append(p)
        if len(out) >= limit:
            break
    return out


def scan_engines(catalog=None, *, app_dir=None, home=None, run_cmd=subprocess.run, which=shutil.which,
                 environ=None, probe=None, work_dir=None):
    """Find and check the engines already on this computer. Bounded and never raises; [] when nothing is found.

    `probe` (hwprobe's dict) makes each record host-assessed (see assess_for_host); without it `ok` only says the
    engine itself works. Records are sorted: usable first, then llama.cpp before others, then newest build."""
    try:
        home = os.path.expanduser(home or "~")
        environ = environ if environ is not None else os.environ
        app_dir = os.path.abspath(app_dir) if app_dir else os.path.dirname(os.path.abspath(__file__))
        own = [os.path.join(app_dir, "engines"), os.path.join(app_dir, "bin")]
        llamas = _dedupe(discover_llama(home, environ, which), own, MAX_LLAMA)
        radiances = _dedupe(discover_radiance(home, app_dir, environ, which), own, MAX_RADIANCE)
        stratas = _dedupe(discover_strata(home, environ, which), own, MAX_STRATA)
        jobs = [("llama", p) for p in llamas] + [("radiance", p) for p in radiances] + [("strata", p) for p in stratas]

        def one(job):
            fam, p = job
            try:
                if fam == "llama":
                    return probe_llama(p, catalog, run_cmd, home)
                if fam == "radiance":
                    return probe_radiance(p, catalog, run_cmd, home, work_dir)
                return probe_strata(p, home)
            except Exception as e:  # noqa: BLE001 - one odd binary must not hide the others
                rec = _record(fam, p, name=fam, reason=f"It couldn't be checked ({type(e).__name__}).")
                return finish_note(rec, home)

        if not jobs:
            return []
        with ThreadPoolExecutor(max_workers=min(4, len(jobs))) as pool:
            recs = list(pool.map(one, jobs))
        if probe:
            recs = assess_for_host(recs, probe, catalog)
        recs.sort(key=lambda r: (not r["ok"], {"llama": 0, "radiance": 1}.get(r["family"], 2), -(r.get("build") or 0), r["path"]))
        return recs
    except Exception:  # noqa: BLE001
        return []


# ------------------------------------------------------------------ oMLX (macOS, Apple Silicon)

# The flags the broker passes `omlx serve` (shiel/runtime/engines.py `_build_omlx_launch`); --help must list each.
OMLX_REQUIRED_FLAGS = ("--base-path", "--model-dir", "--headless")
_OMLX_VERSION_RE = re.compile(r"(\d+(?:\.\d+){1,3})")
OMLX_MARKER = ".shiel-omlx.json"   # written by setup into engines/omlx/: {"tag": ..., "bin": <path inside that folder>}


def omlx_catalog(catalog=None):
    c = (catalog or {}).get("omlx")
    return c if isinstance(c, dict) else {}


def parse_omlx_version(text):
    """The first version number in `omlx --version` output ("omlx 0.8.7", "oMLX v0.8.7-shiel1"), or ""."""
    m = _OMLX_VERSION_RE.search(str(text or ""))
    return m.group(1) if m else ""


def _version_tuple(v):
    out = []
    for part in str(v or "").split("."):
        digits = re.match(r"\d+", part)
        out.append(int(digits.group()) if digits else 0)
    return tuple(out)


def omlx_policy_bin(config_path=None):
    """The `omlx_bin` in models.json's policy (the Model Broker starts that executable), or ""."""
    path = config_path or hostos.env("MODELS_CONFIG") or hostos.config_path("models.json")
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, ValueError):
        return ""
    pol = data.get("policy") if isinstance(data, dict) else None
    val = str((pol or {}).get("omlx_bin") or "").strip() if isinstance(pol, dict) else ""
    return os.path.expanduser(val)


def own_omlx_bin(app_dir):
    """The oMLX setup installed itself (engines/omlx/, see setup_apply._do_omlx_install), or ""."""
    folder = os.path.join(app_dir, "engines", "omlx")
    try:
        with open(os.path.join(folder, OMLX_MARKER), encoding="utf-8") as f:
            rel = str((json.load(f) or {}).get("bin") or "")
    except (OSError, ValueError, AttributeError):
        return ""
    path = os.path.join(folder, rel) if rel else ""
    return path if _is_exe(path) and _inside(path, folder) else ""


def discover_omlx(home, app_dir, policy_bin="", environ=None, which=shutil.which):
    """[(path, source)] of the `omlx` executables on this computer, best first: the one models.json names, the one
    setup installed, then the PATH and the usual bin folders. Each real file once."""
    environ = environ if environ is not None else os.environ
    cands = []
    if policy_bin:
        cands.append((policy_bin, "policy"))
    own = own_omlx_bin(app_dir)
    if own:
        cands.append((own, "shiel"))
    w = which("omlx")
    if w:
        cands.append((w, "path"))
    for d in _bin_dirs(home, environ):
        p = os.path.join(d, "omlx")
        if _is_exe(p):
            cands.append((p, "found"))
    seen, out = set(), []
    for p, src in cands:
        r = _real(p)
        if r in seen or not _is_exe(p):
            continue
        seen.add(r)
        out.append((p, src))
    return out


def probe_omlx(path, source, catalog=None, run_cmd=subprocess.run):
    """Check one `omlx` executable: it runs, prints a version (the catalog's version_marker / min_version when set),
    and `serve --help` lists the flags the broker passes. Nothing is loaded or served.
    Returns {found, ok, path, version, source, reason}; `reason` is a plain sentence when `ok` is false."""
    cat = omlx_catalog(catalog)
    rec = {"found": True, "ok": False, "path": path, "version": "", "source": source, "reason": ""}
    env = {**os.environ, "HF_HUB_OFFLINE": "1"}
    rc, out = _run(run_cmd, [path, "--version"], env=env)
    if rc is None:
        rec["reason"] = f"It can't be run: {_short_err(out)}"
        return rec
    rec["version"] = parse_omlx_version(out)
    if rc != 0 or not rec["version"]:
        rec["reason"] = "It did not print a version number, so it may not be oMLX."
        return rec
    marker = str(cat.get("version_marker") or "").strip().lower()
    if marker and marker not in out.lower():
        rec["reason"] = "This is the stock oMLX, not the Shiel build, which adds per-request LoRA adapters."
        return rec
    min_v = str(cat.get("min_version") or "").strip()
    if min_v and _version_tuple(rec["version"]) < _version_tuple(min_v):
        rec["reason"] = f"Version {rec['version']} is older than the {min_v} Shiel needs."
        return rec
    rc, out = _run(run_cmd, [path, "serve", "--help"], env=env)
    if rc is None or rc != 0:
        rec["reason"] = "Its `serve --help` did not answer."
        return rec
    required = list(cat.get("required_flags") or OMLX_REQUIRED_FLAGS)
    missing = [f for f in required if f not in out]
    if missing:
        rec["reason"] = f"It does not accept {', '.join(missing)}, which Shiel passes."
        return rec
    rec["ok"] = True
    return rec


def find_omlx(catalog=None, *, app_dir=None, home=None, run_cmd=subprocess.run, which=shutil.which, environ=None,
              policy_bin=None):
    """The oMLX Shiel would use on this computer: the first working one, else the best one that doesn't work (with
    its reason), else {"found": False}. Never raises. `policy_bin` is models.json's omlx_bin (read from disk when None)."""
    empty = {"found": False, "ok": False, "path": "", "version": "", "source": "", "reason": ""}
    try:
        home = os.path.expanduser(home or "~")
        app_dir = os.path.abspath(app_dir) if app_dir else os.path.dirname(os.path.abspath(__file__))
        if policy_bin is None:
            policy_bin = omlx_policy_bin()
        first_bad = None
        for path, source in discover_omlx(home, app_dir, policy_bin, environ, which)[:6]:
            rec = probe_omlx(path, source, catalog, run_cmd)
            if rec["ok"]:
                return rec
            first_bad = first_bad or rec
        return first_bad or empty
    except Exception:  # noqa: BLE001
        return empty


# ------------------------------------------------------------------ does it fit this computer

def target_backend(target):
    """The backend a catalog llama.cpp target runs on: mac-arm64 -> metal, linux-cuda13 -> cuda, win-vulkan -> vulkan."""
    t = str(target or "").lower()
    if t.startswith("mac"):
        return "metal"
    for b in ("cuda", "rocm", "vulkan"):
        if b in t:
            return b
    return "cpu"


def host_backends(probe, choices=None):
    """Backends a llama.cpp on this computer may run on, best first. AMD on Linux benchmarks Vulkan against ROCm."""
    accel = (probe or {}).get("accel", "cpu")
    base = target_backend((probe or {}).get("llamaTarget", ""))
    if (choices or {}).get("cpuOnly"):
        return ["cpu"]
    if accel == "cuda":
        return ["cuda"]
    if accel == "rocm":
        return ["rocm", "vulkan"] if (probe or {}).get("osKind") == "linux" else [base]
    if accel == "mac":
        return ["metal"]
    return [base]


def assess_for_host(found, probe, catalog=None, choices=None):
    """Copies of `found` with `ok`, `reason` and `note` adjusted for this computer: its backend must be one the
    plan needs. A CPU-only host takes a CPU build; a GPU host needs the build to show that GPU."""
    accepted = host_backends(probe, choices)
    out = []
    for f in found or []:
        r = dict(f)
        if r.get("ok") and r["family"] == "llama" and r.get("backend") not in accepted:
            have = BACKEND_LABEL.get(r.get("backend"), r.get("backend"))
            need = " or ".join(BACKEND_LABEL.get(b, b) for b in accepted)
            r["ok"] = False
            r["reason"] = (f"It runs on {have}, and Shiel needs a build that runs on {need}." if r.get("backend") != "cpu" or accepted == ["cpu"]
                           else f"It can't see a graphics card, and Shiel needs a build that runs on {need}.")
            finish_note(r)
        elif r.get("ok") and r["family"] == "radiance" and (probe or {}).get("osKind") not in (None, "linux"):
            r["ok"] = False
            r["reason"] = "Radiance runs on Linux with an AMD graphics card only."
            finish_note(r)
        elif r.get("ok") and r["family"] == "radiance" and (probe or {}).get("accel") != "rocm":
            r["ok"] = False
            r["reason"] = "Radiance needs an AMD graphics card."
            finish_note(r)
        out.append(r)
    return out


# ------------------------------------------------------------------ choices

def engine_choice(choices, eid):
    """"pin" | "exclude" | "auto" for one found engine, from choices["engineUse"] = {id: "pin" | "exclude"}."""
    use = (choices or {}).get("engineUse")
    v = use.get(eid) if isinstance(use, dict) else None
    return v if v in ("pin", "exclude") else "auto"


def usable_found(probe, choices=None, catalog=None, family=None):
    """Found engines that are ok for this computer and not excluded, pinned ones first, then newest build.
    Re-assessed against `choices` (cpuOnly changes which backend is wanted)."""
    found = assess_for_host(probe.get("foundEngines") or [], probe, catalog, choices)
    out = [f for f in found if f.get("ok") and engine_choice(choices, f["id"]) != "exclude" and (not family or f["family"] == family)]
    out.sort(key=lambda f: (engine_choice(choices, f["id"]) != "pin", -(f.get("build") or 0), f["path"]))
    return out


def skipped_notes(probe, choices=None, catalog=None, used_ids=()):
    """Sentences for found engines that were not used (too old, wrong backend, excluded...): the install log shows
    them so a person can see why Shiel used its own copy."""
    notes = []
    for f in assess_for_host(probe.get("foundEngines") or [], probe, catalog, choices):
        if f["id"] in used_ids:
            continue
        if f.get("ok") and engine_choice(choices, f["id"]) == "exclude":
            notes.append(f"Found {f['family'] if f['family'] != 'llama' else 'llama.cpp'} at {short_path(f['path'])}, but you chose not to use it, so Shiel uses its own copy.")
        elif not f.get("ok") and f["family"] != "strata":
            notes.append(f["note"])
        elif f["family"] == "strata":
            notes.append(f["note"])
    return notes


def pick_llama_to_use(probe, choices=None, catalog=None):
    """The found llama.cpp setup uses instead of downloading one on a computer that doesn't benchmark: pinned, else
    the newest usable build whose backend is the one Shiel would download. None when there isn't one."""
    want = target_backend(probe.get("llamaTarget", ""))
    if (choices or {}).get("cpuOnly"):
        want = "cpu"
    for f in usable_found(probe, choices, catalog, family="llama"):
        if engine_choice(choices, f["id"]) == "pin" or f.get("backend") == want:
            return f
    return None


def as_candidate(found, replaces=None):
    """A found engine as a plan/benchmark candidate (same shape as engine_bench.eligible_engines entries)."""
    cand = {
        "id": found["id"], "name": found.get("name") or found["family"], "family": found["family"],
        "backend": found.get("backend", "cpu"), "mb": 0, "desc": found.get("note", ""), "source": "found",
        "path": found["path"], "dir": found.get("dir") or os.path.dirname(found["path"]),
        "version": found.get("version", ""), "build": found.get("build"),
        "model_format": "gguf" if found["family"] == "llama" else "rad", "runtime_lora": found["family"] != "strata",
    }
    if replaces:
        cand["replaces"] = replaces["id"]
        cand["fallback"] = replaces
        for k in ("llama_target", "model_format", "runtime_lora"):
            if k in replaces:
                cand[k] = replaces[k]
    return cand


def merge_bench_candidates(cands, probe, choices=None, catalog=None, model_id=None):
    """Put usable found engines in the benchmark list: a found llama.cpp or Radiance takes the place of the
    downloadable one with the same family and backend (so nothing is downloaded for it). Excluded ones are left
    out; a pinned one is the only candidate. Returns (candidates, pinned_entry_or_None)."""
    cands = list(cands or [])
    used = []
    for f in usable_found(probe, choices, catalog):
        if f["family"] not in ("llama", "radiance"):
            continue
        match = next((c for c in cands if c.get("family") == f["family"] and c.get("backend") == f.get("backend")
                      and c.get("source") != "found"), None)
        if f["family"] == "radiance" and match is None:
            continue   # setup_plan only benchmarks Radiance where eligible_engines allowed it
        if match is None and f["family"] == "llama":
            continue   # Shiel doesn't use this backend here (e.g. ROCm on an APU)
        if any(c.get("family") == f["family"] and c.get("backend") == f.get("backend") and c.get("source") == "found" for c in cands):
            continue   # an older found copy of the same engine and backend: the newest one is enough
        cands[cands.index(match)] = as_candidate(f, replaces=match)
        used.append(f)
    pinned = next((f for f in used if engine_choice(choices, f["id"]) == "pin"), None)
    if pinned is None:
        # a pin on a build that didn't replace anything still means "use this one"
        for f in usable_found(probe, choices, catalog, family="llama"):
            if engine_choice(choices, f["id"]) == "pin":
                pinned = f
                cands.insert(0, as_candidate(f))
                break
    return cands, pinned


def found_summary(found, benchmarked=False):
    """The one line Simple mode shows when a found engine is used (or, on a benchmarking computer, tried)."""
    label = {"llama": "llama.cpp", "radiance": "Radiance"}.get(found["family"], found["family"])
    b = f", build {found['build']}" if found.get("build") else (f", {found['version']}" if found.get("version") else "")
    verb = "Tests" if benchmarked else "Uses"
    return f"{verb} the {label} already on this computer ({short_path(found['dir'])}{b})"


# ------------------------------------------------------------------ applying (at install time)

def adopt_found(entry, probe, paths, *, catalog=None, run_cmd=subprocess.run, log=lambda m: None, choices=None):
    """Check a found engine again right before setup uses it, and return its engine meta (what install_engine
    returns), or None when it no longer works. Never writes next to the binary: the meta's `dir` is a Shiel-owned
    work folder under <app dir>/engines/ for the files Shiel generates (the Radiance YAML)."""
    path = entry.get("path") or ""
    if not _is_exe(path):
        log(f"  the engine at {path} is missing")
        return None
    fam = entry.get("family", "llama")
    rec = probe_llama(path, catalog, run_cmd) if fam == "llama" else probe_radiance(path, catalog, run_cmd) if fam == "radiance" else None
    if rec is None:
        return None
    rec = assess_for_host([rec], probe or {}, catalog, choices)[0]
    if not rec["ok"]:
        log("  " + rec["note"])
        return None
    work = os.path.join(paths["engines_dir"], rec["id"])
    os.makedirs(work, exist_ok=True)
    meta = {
        "id": rec["id"], "name": f"{rec['name']} (already installed)", "family": fam, "backend": rec["backend"],
        "dir": work, "bin": rec["path"], "bench_bin": "", "mode": "binary", "env": {},
        "lib_dirs": lib_dirs_for(rec["path"]), "source": "found", "path": rec["path"],
        "version": rec["version"], "build": rec["build"], "target": "",
    }
    if fam == "radiance":
        meta["name"] = "Radiance (already installed)"
    log(f"  using the {fam if fam != 'llama' else 'llama.cpp'} at {rec['path']}" + (f" (build {rec['build']})" if rec.get("build") else ""))
    return meta


# ------------------------------------------------------------------ Shiel's own llama.cpp: status and update

def _build_of_tag(tag):
    m = re.search(r"(\d+)", str(tag or ""))
    return int(m.group(1)) if m else None


def _read_marker(folder, marker_name):
    try:
        with open(os.path.join(folder, marker_name), encoding="utf-8") as f:
            return f.readline().strip()
    except OSError:
        return ""


def _marker_name():
    try:
        import setup_apply   # noqa: PLC0415
        return setup_apply.LLAMA_MARKER
    except Exception:  # noqa: BLE001
        return ".shiel-llama-complete"


def own_llama_status(folder, catalog, *, run_cmd=subprocess.run, marker_name=None):
    """Is the llama.cpp Shiel installed into `folder` older than the catalog's target release?

    {"installed": bool, "path", "build", "tag", "target_tag", "target_build", "outdated", "can_update"}.
    `can_update` is false when `folder` isn't Shiel's own (a marker file is how Shiel recognises its install)."""
    marker_name = marker_name or _marker_name()
    exe = os.path.join(folder, _exe_name("llama-server"))
    target_tag = ((catalog or {}).get("llama_cpp") or {}).get("fallback_tag") or ""
    st = {"installed": _is_exe(exe), "path": exe, "build": None, "tag": _read_marker(folder, marker_name),
          "target_tag": target_tag, "target_build": _build_of_tag(target_tag), "outdated": False, "can_update": False}
    if not st["installed"]:
        return st
    rc, out = _run(run_cmd, [exe, "--version"], _lib_env(exe))
    if rc is not None:
        st["build"] = parse_llama_version(out)["build"]
    if st["build"] is None:
        st["build"] = _build_of_tag(st["tag"])
    st["can_update"] = bool(st["tag"]) and st["target_build"] is not None
    st["outdated"] = bool(st["build"] is not None and st["target_build"] is not None and st["build"] < st["target_build"])
    return st


def _llama_files(extracted, exe_name):
    bench = _exe_name("llama-bench")
    keep = []
    for f in extracted:
        b = os.path.basename(f)
        if b in (exe_name, bench) or b.endswith((".so", ".dylib", ".dll", ".metallib")) or ".so." in b:
            keep.append(f)
    return keep


def update_own_llama(folder, target, catalog, paths, *, resolve_release, downloader, extract_archive,
                     run_cmd=subprocess.run, backend="cpu", access=None, lib_error=None, log=lambda m: None,
                     marker_name=None, probe=None):
    """Update the llama.cpp Shiel installed into `folder` to the catalog's release for `target`.

    Never touches an engine Shiel didn't install: refuses when `folder` has no Shiel marker or is outside the app
    dir. Steps: download and unpack into a scratch folder; check the new binary runs (--version) and sees the
    GPU the old one did (engine_bench.llama_gpu_check); move the old llama files to `<folder>/.previous`
    (replacing an older backup); put the new ones in; check the installed copy runs; on any failure restore the old
    files. Returns {"ok", "updated", "from_build", "to_build", "tag", "message", "rolled_back"}. Does not restart anything."""
    marker_name = marker_name or _marker_name()
    res = {"ok": False, "updated": False, "from_build": None, "to_build": None, "tag": "", "message": "", "rolled_back": False}
    if not (_inside(folder, paths.get("bin_dir")) or _inside(folder, paths.get("engines_dir"))):
        res["message"] = "That llama.cpp isn't one Shiel installed, so Shiel leaves it alone."
        return res
    st = own_llama_status(folder, catalog, run_cmd=run_cmd, marker_name=marker_name)
    res["from_build"] = st["build"]
    if not st["installed"] or not st["tag"]:
        res["message"] = "Shiel's own llama.cpp isn't installed in this folder."
        return res
    try:
        rel = resolve_release(target)
    except Exception as e:  # noqa: BLE001
        res["message"] = f"Couldn't look up the newest llama.cpp ({e})."
        return res
    res["tag"] = rel.get("tag", "")
    new_build = _build_of_tag(rel.get("tag"))
    res["to_build"] = new_build
    if st["build"] is not None and new_build is not None and new_build <= st["build"]:
        res.update(ok=True, message=f"llama.cpp is up to date (build {st['build']}).")
        return res

    exe_name = _exe_name("llama-server")
    scratch = tempfile.mkdtemp(prefix=".shiel-llama-update-", dir=folder)
    prev = os.path.join(folder, ".previous")
    moved = []   # (name) of files moved into prev
    try:
        archive = os.path.join(scratch, rel["name"])
        downloader(rel["url"], archive, expected_sha256=rel.get("sha256"), on_progress=None, catalog=catalog)
        stage = os.path.join(scratch, "new")
        extracted = extract_archive(archive, stage)
        files = _llama_files(extracted, exe_name)
        new_exe = next((f for f in files if os.path.basename(f) == exe_name), None)
        if not new_exe:
            raise RuntimeError("llama-server binary not found inside the downloaded archive")
        newdir = os.path.join(scratch, "ready")
        os.makedirs(newdir)
        for f in files:
            shutil.copy2(f, os.path.join(newdir, os.path.basename(f)))
        extra = rel.get("cudart") or rel.get("extra")
        if extra:
            rt_archive = os.path.join(scratch, extra["name"])
            downloader(extra["url"], rt_archive, expected_sha256=extra.get("sha256"), on_progress=None, catalog=catalog)
            for f in _llama_files(extract_archive(rt_archive, os.path.join(scratch, "cudart")), exe_name):
                if os.path.basename(f) not in (exe_name, _exe_name("llama-bench")):
                    shutil.copy2(f, os.path.join(newdir, os.path.basename(f)))
        ready_exe = os.path.join(newdir, exe_name)
        if sys.platform != "win32":
            os.chmod(ready_exe, 0o755)
            bench = os.path.join(newdir, _exe_name("llama-bench"))
            if os.path.isfile(bench):
                os.chmod(bench, 0o755)
        problem = _check_runs(ready_exe, newdir, backend, run_cmd, access, lib_error)
        if problem:
            res["message"] = f"The new llama.cpp ({rel.get('tag')}) didn't pass its check, so Shiel kept the current one. {problem}"
            return res

        # swap: old llama files -> .previous, new ones in
        if os.path.isdir(prev):
            shutil.rmtree(prev, ignore_errors=True)
        os.makedirs(prev)
        new_names = sorted(os.listdir(newdir))
        names = sorted(set(new_names) | ({os.path.basename(f) for f in glob.glob(os.path.join(folder, "libcudart*"))} if extra else set()))
        old_marker = _read_marker(folder, marker_name)
        placed = []
        try:
            for n in names:
                src = os.path.join(folder, n)
                if os.path.lexists(src):
                    os.replace(src, os.path.join(prev, n))
                    moved.append(n)
            for n in new_names:
                os.replace(os.path.join(newdir, n), os.path.join(folder, n))
                placed.append(n)
            problem = _check_runs(os.path.join(folder, exe_name), folder, backend, run_cmd, access, lib_error)
            if problem:
                raise RuntimeError(problem)
            with open(os.path.join(folder, marker_name), "w", encoding="utf-8") as mf:
                mf.write(f"{rel.get('tag', '')}\n")
        except Exception as e:  # noqa: BLE001 - put the old files back
            for n in placed:
                try:
                    os.remove(os.path.join(folder, n))
                except OSError:
                    pass
            for n in moved:
                os.replace(os.path.join(prev, n), os.path.join(folder, n))
            if old_marker:
                with open(os.path.join(folder, marker_name), "w", encoding="utf-8") as mf:
                    mf.write(old_marker + "\n")
            shutil.rmtree(prev, ignore_errors=True)
            res.update(rolled_back=True, message=f"The new llama.cpp ({rel.get('tag')}) failed after it was put in place ({e}), so Shiel restored the old one.")
            log("  " + res["message"])
            return res
        res.update(ok=True, updated=True, message=f"Updated llama.cpp from build {st['build']} to {rel.get('tag')}. The old copy is kept in {short_path(prev)} for rollback.")
        log("  " + res["message"])
        return res
    except Exception as e:  # noqa: BLE001 - nothing was changed before the swap
        res["message"] = f"Couldn't update llama.cpp ({e}). The current one is untouched."
        return res
    finally:
        shutil.rmtree(scratch, ignore_errors=True)


def rollback_own_llama(folder, paths, *, marker_name=None):
    """Put back the llama.cpp kept in `<folder>/.previous` by update_own_llama. True when something was restored."""
    marker_name = marker_name or _marker_name()
    prev = os.path.join(folder, ".previous")
    if not (_inside(folder, paths.get("bin_dir")) or _inside(folder, paths.get("engines_dir"))) or not os.path.isdir(prev):
        return False
    names = os.listdir(prev)
    if _exe_name("llama-server") not in names:
        return False
    for n in names:
        os.replace(os.path.join(prev, n), os.path.join(folder, n))
    shutil.rmtree(prev, ignore_errors=True)
    return True


def _check_runs(exe, folder, backend, run_cmd, access, lib_error):
    """"" when a llama-server runs (and, for a GPU build, lists a GPU), else the sentence to show."""
    env = _lib_env(exe)
    rc, out = _run(run_cmd, [exe, "--version"], env)
    if rc is None:
        return f"It didn't start ({out})."
    if _missing_library(out):
        return (lib_error(out) if lib_error else "") or "It needs a system library this computer doesn't have."
    if rc != 0 and not parse_llama_version(out)["build"]:
        return f"It didn't start ({_short_err(out)})."
    if backend in ("vulkan", "rocm", "cuda"):
        try:
            import engine_bench   # noqa: PLC0415
            return engine_bench.llama_gpu_check(exe, backend, env, run_cmd=run_cmd, access=access, lib_error=lib_error)
        except Exception:  # noqa: BLE001
            return ""
    return ""


# ------------------------------------------------------------------ health: "the engine at PATH is missing"

def engine_path_problem(stack):
    """A plain sentence when the engine a stack points at is gone or can't run, else "". Reads stack.json's
    `engine.bin` / `llama_bin`; a Docker-run engine has no path to check."""
    stack = stack or {}
    eng = stack.get("engine") if isinstance(stack.get("engine"), dict) else {}
    if eng.get("mode") == "docker":
        return ""
    path = eng.get("bin") or stack.get("llama_bin") or ""
    if not path:
        return ""
    if os.path.sep not in path and (os.path.altsep is None or os.path.altsep not in path):
        return ""   # a bare command name is looked up on PATH at start
    if not os.path.isfile(path):
        found = " (an engine Shiel found on this computer)" if is_found(eng) else ""
        return f"The engine at {path} is missing{found}. Run `shiel setup` to point Shiel at an engine again."
    if sys.platform != "win32" and not os.access(path, os.X_OK):
        return f"The engine at {path} can't be run (it isn't executable)."
    return ""
