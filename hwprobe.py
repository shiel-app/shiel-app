"""Hardware and installed-software probe for Shiel's setup wizard and `shiel doctor`.

Standard library only. Works on macOS (Apple Silicon and Intel), Linux (NVIDIA, AMD, CPU),
and Windows (NVIDIA, Vulkan/AMD, CPU). Every external command has a short timeout and fails
softly so the probe never blocks or crashes when a tool or network service is absent.

Independent probes (sysctl/ioreg, node -v, docker, tailscale, loopback HTTP pings, the GGUF cache
scan) run concurrently on a small thread pool; results are merged in a fixed order so the payload
is identical to a sequential run.
"""
import concurrent.futures
import hashlib
import json
import os
import platform
import re
import shutil
import socket
import subprocess
import sys
import urllib.error
import urllib.request

import hostos

HERE = os.path.dirname(os.path.abspath(__file__))
CATALOG_PATH = os.path.join(HERE, "catalog.json")


def load_catalog(path=CATALOG_PATH):
    with open(path, encoding="utf-8") as f:
        return json.load(f)


def _run(args, timeout=3):
    try:
        env = dict(os.environ)
        env["LC_ALL"] = "C"
        p = subprocess.run(args, capture_output=True, text=True, timeout=timeout, env=env)
        return p.returncode, (p.stdout or "").strip(), (p.stderr or "").strip()
    except (OSError, subprocess.SubprocessError):
        return -1, "", ""


def _http_json(url, headers=None, timeout=1.5):
    req = urllib.request.Request(url, headers=headers or {})
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(req, timeout=timeout) as r:
            return json.loads(r.read().decode("utf-8", errors="replace"))
    except (OSError, ValueError, urllib.error.URLError):
        return None


def _which(name, extra_dirs=None):
    dirs = list(extra_dirs or [])
    home = os.path.expanduser("~")
    if sys.platform != "win32":
        dirs.extend([
            os.path.join(home, ".local", "share", "shiel-app", "bin"),
            os.path.join(home, ".local", "bin"),
            *hostos.tool_dirs(),
        ])
    else:
        local_app = os.environ.get("LOCALAPPDATA", os.path.join(home, "AppData", "Local"))
        dirs.extend([
            os.path.join(local_app, "Shiel", "bin"),
            os.path.join(local_app, "Shiel", "app", "bin"),
        ])
    found = shutil.which(name)
    if found:
        return found
    exts = ("", ".exe", ".cmd", ".bat") if sys.platform == "win32" else ("",)
    for d in dirs:
        for ext in exts:
            cand = os.path.join(d, name + ext)
            if os.path.isfile(cand) and os.access(cand, os.X_OK):
                return cand
    return None


# ------------------------------------------------------------------ parsers (pure, unit-tested)

def parse_nvidia_smi(text):
    """Parse `nvidia-smi --query-gpu=name,memory.total,driver_version[,compute_cap] --format=csv,noheader,nounits`."""
    gpus = []
    for line in (text or "").splitlines():
        parts = [p.strip() for p in line.split(",")]
        if len(parts) < 2:
            continue
        try:
            vram_gb = round(float(parts[1]) / 1024.0, 1)
        except ValueError:
            continue
        driver = parts[2] if len(parts) > 2 else ""
        driver_major = 0
        m_drv = re.match(r"(\d+)", driver)
        if m_drv:
            driver_major = int(m_drv.group(1))
        compute_cap = None
        if len(parts) > 3:
            try:
                compute_cap = float(parts[3])
            except ValueError:
                compute_cap = None
        gpu = {
            "vendor": "nvidia",
            "name": parts[0],
            "vram_gb": vram_gb,
            "driver": driver,
        }
        if driver_major:
            gpu["driver_major"] = driver_major
        if compute_cap is not None:
            gpu["compute_cap"] = compute_cap
        gpus.append(gpu)
    return gpus


def parse_amd_gfx_target(text):
    """Extract AMD GPU ISA target like 'gfx1201', 'gfx1100', 'gfx1151' from rocminfo/sysfs text."""
    for m in re.finditer(r"\b(gfx[0-9a-f]{3,4})\b", text or "", re.I):
        tag = m.group(1).lower()
        if tag != "gfx000":
            return tag
    return ""


def parse_kfd_gfx_version(val):
    """Convert Linux KFD sysfs `gfx_target_version` integer (e.g. 120001 -> 'gfx1201', 110501 -> 'gfx1151')."""
    try:
        n = int(str(val).strip())
    except (ValueError, TypeError):
        return ""
    if n <= 0:
        return ""
    major = n // 10000
    minor = (n % 10000) // 100
    step = n % 100
    if major <= 0:
        return ""
    return f"gfx{major}{minor:x}{step:x}"


# Linux AMD paths (module constants so tests can point them at a fake tree).
_SYS_DRM = "/sys/class/drm"
_SYS_KFD_NODES = "/sys/class/kfd/kfd/topology/nodes"
_DEV_KFD = "/dev/kfd"
_DEV_DRI = "/dev/dri"
_VULKAN_ICD_DIRS = ("/usr/share/vulkan/icd.d", "/etc/vulkan/icd.d", "/usr/local/share/vulkan/icd.d")


def _read_text(path):
    try:
        with open(path, encoding="utf-8", errors="replace") as f:
            return f.read().strip()
    except OSError:
        return ""


def _read_int(path):
    try:
        return int(_read_text(path).split()[0])
    except (ValueError, IndexError):
        return 0


def _kfd_gpu_nodes(nodes_dir):
    """[(gfx target, render minor)] for each GPU node of the KFD topology (the CPU node has target 0)."""
    out = []
    try:
        names = sorted(os.listdir(nodes_dir), key=lambda n: (len(n), n))
    except OSError:
        return out
    for node in names:
        text = _read_text(os.path.join(nodes_dir, node, "properties"))
        m = re.search(r"^gfx_target_version\s+(\d+)", text, re.M)
        gfx = parse_kfd_gfx_version(m.group(1)) if m else ""
        if not gfx:
            continue
        r = re.search(r"^drm_render_minor\s+(\d+)", text, re.M)
        out.append((gfx, int(r.group(1)) if r else 0))
    return out


def read_amd_sysfs(drm_dir=None, kfd_nodes_dir=None):
    """The AMD GPU in /sys, with no ROCm tools needed: `{found, vram_gb, gtt_gb, name, gfx}`.

    With several AMD GPUs the one with the most dedicated memory wins (a graphics card over the
    processor's built-in GPU). Its gfx target comes from the KFD node that drives the same device
    (matched through the render node), not just the first node, which may be the built-in GPU."""
    drm_dir = drm_dir or _SYS_DRM
    kfd_nodes_dir = kfd_nodes_dir or _SYS_KFD_NODES
    best = {"found": False, "vram_gb": 0.0, "gtt_gb": 0.0, "name": "", "gfx": "", "_dev": ""}
    try:
        cards = sorted(os.listdir(drm_dir))
    except OSError:
        cards = []
    for c in cards:
        if not re.fullmatch(r"card\d+", c):
            continue
        dev = os.path.join(drm_dir, c, "device")
        if _read_text(os.path.join(dev, "vendor")).lower() != "0x1002":
            continue
        vram = _read_int(os.path.join(dev, "mem_info_vram_total")) / (1024 ** 3)
        gtt = _read_int(os.path.join(dev, "mem_info_gtt_total")) / (1024 ** 3)
        if best["found"] and (vram, gtt) <= (best["vram_gb"], best["gtt_gb"]):
            continue
        best.update(found=True, vram_gb=round(vram, 1), gtt_gb=round(gtt, 1),
                    name=_read_text(os.path.join(dev, "product_name")), _dev=os.path.realpath(dev))
    nodes = _kfd_gpu_nodes(kfd_nodes_dir)
    if nodes:
        minor = 0
        if best["_dev"]:
            try:
                for n in sorted(os.listdir(drm_dir)):
                    m = re.fullmatch(r"renderD(\d+)", n)
                    if m and os.path.realpath(os.path.join(drm_dir, n, "device")) == best["_dev"]:
                        minor = int(m.group(1))
                        break
            except OSError:
                pass
        best["gfx"] = next((g for g, rm in nodes if minor and rm == minor), nodes[0][0])
    best.pop("_dev", None)
    return best


def vulkan_amd_icd_present(dirs=None):
    """True when a Mesa RADV (or AMD's own) Vulkan driver file is installed (mesa-vulkan-drivers on Ubuntu)."""
    for d in (dirs or _VULKAN_ICD_DIRS):
        try:
            for n in os.listdir(d):
                if n.endswith(".json") and ("radeon" in n.lower() or "amd" in n.lower()):
                    return True
        except OSError:
            continue
    return False


def amd_device_access(kfd_path=None, dri_dir=None):
    """Whether this user may open the GPU device files from a service that starts at boot.

    Shiel's services are systemd user units started before any desktop login, so they don't get the
    ACL the desktop session adds to /dev/dri/renderD* and /dev/kfd. They need the user to be in the
    group that owns those files (`render` on Ubuntu). os.access() would say yes from a desktop
    session, so this compares group membership instead.

    Returns None when it doesn't apply (not Linux, no such device files, root), else
    `{ok, relogin, groups, fix}`: `relogin` means the user is already in the groups on disk but this
    session started before that, `fix` is the exact command to run when they are not."""
    if not sys.platform.startswith("linux"):
        return None
    try:
        import grp   # noqa: PLC0415
        import pwd   # noqa: PLC0415
    except ImportError:
        return None
    if os.geteuid() == 0:
        return None
    kfd_path = kfd_path or _DEV_KFD
    dri_dir = dri_dir or _DEV_DRI
    paths = [kfd_path] if os.path.exists(kfd_path) else []
    try:
        paths += [os.path.join(dri_dir, n) for n in sorted(os.listdir(dri_dir)) if n.startswith("renderD")]
    except OSError:
        pass
    if not paths:
        return None
    try:
        me = pwd.getpwuid(os.getuid())
    except KeyError:
        return None
    session = set(os.getgroups()) | {os.getgid()}
    names, missing_now, missing_on_disk = [], [], []
    for p in paths:
        try:
            gid = os.stat(p).st_gid
            g = grp.getgrgid(gid)
        except (OSError, KeyError):
            continue
        gid = g.gr_gid
        if g.gr_name not in names:
            names.append(g.gr_name)
        if gid in session:
            continue
        missing_now.append(g.gr_name)
        if me.pw_name not in g.gr_mem and gid != me.pw_gid:
            missing_on_disk.append(g.gr_name)
    if not names:
        return None
    want = [n for n in ("render", "video") if n in names or _group_exists(grp, n)]
    want += [n for n in names if n not in want]
    fix = f"sudo usermod -aG {','.join(want)} $USER"
    return {
        "ok": not missing_now,
        "relogin": bool(missing_now) and not missing_on_disk,
        "groups": want,
        "fix": fix,
    }


def _group_exists(grp, name):
    try:
        grp.getgrnam(name)
        return True
    except KeyError:
        return False



def parse_glibc_version():
    """Return [major, minor] for glibc on Linux, or [] elsewhere."""
    if not sys.platform.startswith("linux"):
        return []
    try:
        lib, ver = platform.libc_ver()
        if lib == "glibc" and ver:
            nums = [int(x) for x in ver.split(".")[:2] if x.isdigit()]
            if len(nums) == 2:
                return nums
    except Exception:
        pass
    return []


def parse_cuda_version(text):
    m = re.search(r"CUDA Version:\s*([\d.]+)", text or "")
    return m.group(1) if m else ""


def parse_ioreg_gpu_info(text):
    """Extract Apple Silicon GPU name and core count from `ioreg -r -d 1 -w 0 -c IOAccelerator`."""
    for block in re.split(r"\n(?=\+-o )", text or ""):
        model = re.search(r'"model"\s*=\s*"([^"]+)"', block)
        cores = re.search(r'"gpu-core-count"\s*=\s*(\d+)', block)
        if model or cores:
            return {
                "vendor": "apple",
                "name": model.group(1) if model else "Apple GPU",
                "cores": int(cores.group(1)) if cores else None,
            }
    return None


def parse_amd_rocm_version(text):
    m = re.search(r"(\d+\.\d+(?:\.\d+)?)", text or "")
    return m.group(1) if m else ""


def parse_vulkaninfo(text):
    """Parse `vulkaninfo --summary` for discrete GPU names."""
    devices = []
    cur = {}
    for line in (text or "").splitlines():
        m_name = re.search(r"deviceName\s*=\s*(.+)$", line)
        m_type = re.search(r"deviceType\s*=\s*(\S+)", line)
        if m_name:
            cur["name"] = m_name.group(1).strip()
        if m_type:
            cur["type"] = m_type.group(1).strip()
            if cur.get("name"):
                devices.append(cur)
                cur = {}
    return devices


def parse_ollama_tags(payload):
    """Parse Ollama `/api/tags` JSON into [{tag, gb}]."""
    out = []
    for m in (payload or {}).get("models") or []:
        if not isinstance(m, dict) or not isinstance(m.get("name"), str):
            continue
        size = m.get("size") or 0
        out.append({"tag": m["name"], "gb": round(size / (1024 ** 3), 1)})
    return out


def parse_node_version(text):
    m = re.search(r"v?(\d+)\.(\d+)\.(\d+)", text or "")
    if not m:
        return None
    major, minor, patch = int(m.group(1)), int(m.group(2)), int(m.group(3))
    return {"version": f"{major}.{minor}.{patch}", "major": major, "ok": major >= 20}


def parse_tailscale_status(payload):
    if not isinstance(payload, dict):
        return {"installed": False, "logged_in": False, "dns_name": ""}
    state = payload.get("BackendState") or ""
    self_node = payload.get("Self") or {}
    dns = (self_node.get("DNSName") or "").rstrip(".")
    return {
        "installed": True,
        "logged_in": state == "Running" and bool(dns),
        "state": state,
        "dns_name": dns,
    }


def parse_drawthings_version(text):
    m = re.search(r"(\d+\.\d+(?:\.\d+)?)", text or "")
    return m.group(1) if m else ""


def parse_meminfo_total_gb(text):
    m = re.search(r"^MemTotal:\s+(\d+)\s+kB", text or "", re.M)
    return round(int(m.group(1)) / (1024 * 1024), 1) if m else 0.0


def parse_windows_wmi_gpus(text):
    """Parse PowerShell `Get-CimInstance Win32_VideoController | ConvertTo-Json` output."""
    try:
        data = json.loads(text)
    except (ValueError, TypeError):
        return []
    if isinstance(data, dict):
        data = [data]
    gpus = []
    for item in data or []:
        if not isinstance(item, dict):
            continue
        name = str(item.get("Name") or "").strip()
        ram = int(item.get("AdapterRAM") or 0)
        if not name:
            continue
        low = name.lower()
        vendor = "nvidia" if "nvidia" in low else "amd" if ("amd" in low or "radeon" in low) else "intel" if "intel" in low else "other"
        gpu = {"vendor": vendor, "name": name, "vram_gb": round(ram / (1024 ** 3), 1)}
        if 0xFFF00000 <= ram <= 0xFFFFFFFF:
            # AdapterRAM is a 32-bit field: it saturates at 4 GB, so the real size is unknown
            gpu["vram_gb"] = 4.0
            gpu["vram_capped"] = True
        gpus.append(gpu)
    return gpus


# ------------------------------------------------------------------ live system probes

def _lan_ip():
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect(("8.8.8.8", 80))
        return s.getsockname()[0]
    except OSError:
        return "127.0.0.1"
    finally:
        s.close()


def _disk_free(path=None):
    """(free GB, label) of the volume holding `path` (default: the home folder). A path that does not
    exist yet is measured at its nearest existing parent."""
    target = path or os.path.expanduser("~")
    while target and not os.path.exists(target):
        parent = os.path.dirname(target)
        if parent == target:
            break
        target = parent
    if not os.path.exists(target):
        target = os.path.sep
    try:
        usage = shutil.disk_usage(target)
        free_gb = round(usage.free / (1024 ** 3), 1)
    except OSError:
        free_gb = 0.0
    label = target
    if sys.platform == "darwin":
        label = "Macintosh HD"
        try:
            for n in os.listdir("/Volumes"):
                p = os.path.join("/Volumes", n)
                if os.path.islink(p) and os.path.realpath(p) == "/":
                    label = n
                    break
        except OSError:
            pass
    elif sys.platform == "win32":
        label = os.path.splitdrive(os.path.abspath(target))[0] or "C:"
    else:
        label = "/home" if target.startswith("/home") else "/"
    return free_gb, label


def _mac_is_apple_silicon():
    """True when the Mac has an Apple Silicon CPU even though this process reports x86_64 (Rosetta)."""
    rc, out, _ = _run(["sysctl", "-n", "hw.optional.arm64"], timeout=2)
    return rc == 0 and out.strip() == "1"


def _os_kind_arch():
    """(os_kind, arch) from the interpreter alone: no subprocesses, safe to call first."""
    arch = platform.machine().lower()
    if arch in ("x86_64", "amd64"):
        arch_norm = "x64"
    elif arch in ("arm64", "aarch64"):
        arch_norm = "arm64"
    else:
        arch_norm = arch
    if sys.platform == "darwin" and arch_norm == "x64" and _mac_is_apple_silicon():
        arch_norm = "arm64"   # an x86_64 interpreter under Rosetta on an M-series Mac
    os_kind = "mac" if sys.platform == "darwin" else ("windows" if sys.platform == "win32" else "linux")
    return os_kind, arch_norm


def cpu_llama_target(os_kind, arch):
    """llama.cpp build for a host with no usable GPU backend. Linux arm64 needs its own build: the
    `linux-cpu` assets are x64-only and would not run there."""
    if os_kind == "mac":
        return "mac-x64"
    if os_kind == "windows":
        return "win-cpu"
    return "linux-arm64" if arch == "arm64" else "linux-cpu"


def has_graphical_session(environ=None):
    """True when the probing process runs inside a desktop session on Linux: DISPLAY or
    WAYLAND_DISPLAY is set, or XDG_SESSION_TYPE is x11 or wayland. setup_server.py is started by
    the desktop app inside the user's session, so these are set there and not under a bare ssh
    login or a systemd service. Pass `environ` (a dict) to test; default is os.environ."""
    env = os.environ if environ is None else environ
    return bool(env.get("DISPLAY") or env.get("WAYLAND_DISPLAY")
                or str(env.get("XDG_SESSION_TYPE", "")).strip().lower() in ("x11", "wayland"))


# RAM (GB) a Linux desktop session keeps for itself on a CPU-only computer. Measured on an Ubuntu
# 24.04 arm64 desktop VM (GNOME on Xorg, Shiel Desktop running, model loaded): WebKitWebProcess
# 439 MB, gnome-shell 391, Xorg 173, shiel-desktop 150, mutter 110, xdg-desktop-portal 107,
# server.py 78, i.e. about 1.8-2.2 GB of overhead beside llama-server. 3.0 GB is that plus
# headroom for page cache and a browser tab; the earlier 2.0 GB reserve got llama-server OOM-killed.
_LINUX_DESKTOP_RESERVE_GB = 3.0
_LINUX_HEADLESS_RESERVE_GB = 2.0


def cpu_sys_reserve_floor(os_kind, desktop=False):
    """Smallest RAM (GB) kept for the OS on a CPU-only computer. A headless Linux box has no
    desktop-class background load, so it keeps 2 GB; a Linux desktop session keeps 4 GB (see
    _LINUX_DESKTOP_RESERVE_GB). macOS and Windows keep 3 GB. `desktop` is has_graphical_session()."""
    if os_kind != "linux":
        return 3.0
    return _LINUX_DESKTOP_RESERVE_GB if desktop else _LINUX_HEADLESS_RESERVE_GB


# Used when the computer's memory can't be read: small enough that setup picks a model that runs anywhere.
_RAM_FALLBACK_GB = 8.0
RAM_UNKNOWN_NOTE = "Couldn't read how much memory this computer has, so setup picked a small model"


def _windows_ram_gb():
    """Installed RAM in GB through GlobalMemoryStatusEx (no subprocess), or 0.0 when unavailable.

    ullTotalPhys is what Windows reports as usable physical memory, a little under the installed
    amount, which is the right figure for fit checks."""
    try:
        import ctypes

        class _MemStatus(ctypes.Structure):
            _fields_ = [("dwLength", ctypes.c_ulong), ("dwMemoryLoad", ctypes.c_ulong),
                        ("ullTotalPhys", ctypes.c_ulonglong), ("ullAvailPhys", ctypes.c_ulonglong),
                        ("ullTotalPageFile", ctypes.c_ulonglong), ("ullAvailPageFile", ctypes.c_ulonglong),
                        ("ullTotalVirtual", ctypes.c_ulonglong), ("ullAvailVirtual", ctypes.c_ulonglong),
                        ("sullAvailExtendedVirtual", ctypes.c_ulonglong)]

        st = _MemStatus()
        st.dwLength = ctypes.sizeof(_MemStatus)
        if ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(st)):
            return round(st.ullTotalPhys / (1024 ** 3), 1)
    except Exception:
        pass
    return 0.0


def _os_and_cpu():
    _, arch_norm = _os_kind_arch()
    ram_known = True

    cores = os.cpu_count() or 1
    # platform.processor() shells out to `uname -p` on macOS and Linux; only fall back to it when the
    # platform-specific source below finds nothing.
    cpu = ""
    host = socket.gethostname().split(".")[0] or "localhost"

    if sys.platform == "darwin":
        os_kind = "mac"
        ver = platform.mac_ver()[0] or ""
        os_name = f"macOS {ver}".strip()
        # One sysctl for both keys (an unknown key is skipped, the other still prints).
        _, out, _ = _run(["sysctl", "-n", "machdep.cpu.brand_string", "hw.memsize"])
        mem_s = ""
        for line in out.splitlines():
            line = line.strip()
            if line.isdigit():
                mem_s = mem_s or line
            elif line and not cpu:
                cpu = line
        ram_gb = round(int(mem_s) / (1024 ** 3), 1) if mem_s.isdigit() and int(mem_s) > 0 else 0.0
    elif sys.platform == "win32":
        os_kind = "windows"
        os_name = f"Windows {platform.release()}"
        # Memory comes from GlobalMemoryStatusEx (instant, no PowerShell). PowerShell starts slowly, so the
        # CPU name and, only if that call failed, the memory query run side by side.
        ram_gb = _windows_ram_gb()
        with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
            f_cpu = pool.submit(_run, [
                "powershell", "-NoProfile", "-Command",
                "(Get-CimInstance Win32_Processor | Select-Object -First 1 -ExpandProperty Name)"
            ], timeout=4)
            f_mem = None if ram_gb > 0 else pool.submit(_run, [
                "powershell", "-NoProfile", "-Command",
                "(Get-CimInstance Win32_ComputerSystem).TotalPhysicalMemory"
            ], timeout=4)
            rc, out, _ = f_cpu.result()
            if f_mem is not None:
                rc_mem, mem_out, _ = f_mem.result()
                if rc_mem == 0 and mem_out.strip().isdigit():
                    ram_gb = round(int(mem_out.strip()) / (1024 ** 3), 1)
        if rc == 0 and out:
            cpu = out.splitlines()[0].strip()
    else:
        os_kind = "linux"
        os_name = f"Linux {platform.release()}"
        try:
            with open("/etc/os-release", encoding="utf-8") as f:
                m = re.search(r'^PRETTY_NAME="?([^"\n]+)', f.read(), re.M)
                if m:
                    os_name = m.group(1)
        except OSError:
            pass
        try:
            with open("/proc/cpuinfo", encoding="utf-8") as f:
                m = re.search(r"^model name\s*:\s*(.+)$", f.read(), re.M)
                if m:
                    cpu = m.group(1).strip()
        except OSError:
            pass
        try:
            with open("/proc/meminfo", encoding="utf-8") as f:
                ram_gb = parse_meminfo_total_gb(f.read()) or 0.0
        except OSError:
            ram_gb = 0.0

    if not cpu:
        cpu = platform.processor() or platform.machine()
    if not ram_gb or ram_gb <= 0:
        ram_gb, ram_known = _RAM_FALLBACK_GB, False
    return {
        "ram_known": ram_known,
        "os_kind": os_kind,
        "os_name": os_name,
        "arch": arch_norm,
        "cpu": cpu,
        "cores": cores,
        "ram_gb": ram_gb,
        "host": host,
    }


def _probe_gpu(sysinfo):
    """Detect the accelerator. `sysinfo["ram_gb"]` is read only after the GPU commands have run, so
    probe_machine() can pass a lazy sysinfo and overlap this with the slower CPU/RAM probe."""
    os_kind = sysinfo["os_kind"]
    arch = sysinfo["arch"]

    # 1. Apple Silicon
    if os_kind == "mac" and arch == "arm64":
        _, ioreg_out, _ = _run(["ioreg", "-r", "-d", "1", "-w", "0", "-c", "IOAccelerator"])
        g = parse_ioreg_gpu_info(ioreg_out) or {"vendor": "apple", "name": "Apple GPU", "cores": None}
        desc = f"{g['cores']}-core GPU (Metal)" if g.get("cores") else "Apple GPU (Metal)"
        ram_gb = sysinfo["ram_gb"]
        sys_res = round(min(8.0, max(3.5, ram_gb * 0.14)), 1)
        return {
            "accel": "mac",
            "gpu_desc": desc,
            "gpus": [g],
            "pools": [{"id": "main", "label": "Unified memory", "gb": ram_gb, "sys": sys_res}],
            "llama_target": "mac-arm64",
            "torch": "PyTorch for Apple Silicon (MPS)",
            "rocm_found": False,
            "rocm_version": "",
            "gpu_info": {"vendor": "apple", "name": g.get("name", "Apple GPU")},
        }

    # 2. NVIDIA (Linux or Windows)
    nv = _which("nvidia-smi")
    if nv:
        # The plain `nvidia-smi` banner (for the CUDA version) is only needed when the query finds a
        # GPU, which is nearly always the case once nvidia-smi exists, so run both at once.
        with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
            f_query = pool.submit(_run, [nv, "--query-gpu=name,memory.total,driver_version,compute_cap",
                                         "--format=csv,noheader,nounits"])
            f_full = pool.submit(_run, [nv])
            rc, out, _ = f_query.result()
            if rc != 0 or not out:
                rc, out, _ = _run([nv, "--query-gpu=name,memory.total,driver_version",
                                   "--format=csv,noheader,nounits"])
            gpus = parse_nvidia_smi(out) if rc == 0 else []
            full_out = f_full.result()[1] if gpus else ""
        if gpus:
            ram_gb = sysinfo["ram_gb"]
            cuda = parse_cuda_version(full_out)
            best = max(gpus, key=lambda x: x["vram_gb"])
            drv_major = int(best.get("driver_major") or 0)
            cc = best.get("compute_cap")
            is_blackwell = bool(cc is not None and cc >= 12.0) or bool(re.search(r"\bRTX\s*50\d\d\b|\bGB10\b|\bBlackwell\b", best["name"], re.I))
            cuda_major = int(cuda.split(".")[0]) if cuda and cuda.split(".")[0].isdigit() else 0
            supports_cuda13 = drv_major >= 580 or cuda_major >= 13
            extra = []
            if cuda:
                extra.append(f"CUDA {cuda}")
            if best.get("driver"):
                extra.append(f"driver {best['driver'].split('.')[0]}")
            suffix = f" ({', '.join(extra)})" if extra else ""
            sys_ram = round(min(6.0, max(3.0, ram_gb * 0.12)), 1)
            if os_kind == "windows":
                llama_target = "win-cuda"
            elif arch == "arm64":
                llama_target = "linux-arm64-cuda13"
            elif supports_cuda13:
                llama_target = "linux-cuda13"
            else:
                llama_target = "linux-cuda"
            return {
                "accel": "cuda",
                "gpu_desc": f"{best['name']}, {int(round(best['vram_gb']))} GB{suffix}",
                "gpus": gpus,
                "pools": [
                    {"id": "vram", "label": "GPU memory", "gb": round(best["vram_gb"], 1), "sys": 0.8},
                    {"id": "ram", "label": "System RAM", "gb": ram_gb, "sys": sys_ram},
                ],
                "llama_target": llama_target,
                "torch": f"PyTorch for CUDA {cuda or '12.8'}",
                "rocm_found": False,
                "rocm_version": "",
                "gpu_info": {
                    "vendor": "nvidia",
                    "name": best["name"],
                    "vram_gb": round(best["vram_gb"], 1),
                    "driver": best.get("driver", ""),
                    "driver_major": drv_major,
                    "cuda": cuda,
                    "compute_cap": cc,
                    "is_blackwell": is_blackwell,
                    "supports_cuda13": supports_cuda13,
                },
            }

    # 3. Linux AMD (sysfs + KFD + ROCm/Vulkan). Works on a stock Ubuntu with no ROCm installed: the
    #    card, its memory and its gfx target all come from sysfs.
    #    The Vulkan/ROCm llama.cpp builds are x64-only; arm64 falls through to the CPU build.
    if os_kind == "linux" and arch == "x64":
        amd = read_amd_sysfs()
        amd_vram_gb = amd["vram_gb"]
        amd_gtt_gb = amd["gtt_gb"]
        sysfs_name = amd["name"]
        gfx_target = amd["gfx"]
        # An APU: a small dedicated carve-out (0.5-2 GB) and the rest of the model in shared (GTT) memory.
        amd_apu = bool(amd["found"]) and amd_vram_gb < 4.0 and amd_gtt_gb >= 4.0

        vk_name = ""
        vulkan_ok = False
        if _which("vulkaninfo"):
            rc, vk_out, _ = _run(["vulkaninfo", "--summary"])
            if rc == 0:
                vulkan_ok = True
                for d in parse_vulkaninfo(vk_out):
                    if "DISCRETE" in d.get("type", "") or "radeon" in d.get("name", "").lower():
                        vk_name = d["name"]
                        break
        if not vulkan_ok:
            for lib in ("/usr/lib/x86_64-linux-gnu/libvulkan.so.1", "/usr/lib/aarch64-linux-gnu/libvulkan.so.1",
                        "/usr/lib64/libvulkan.so.1", "/usr/lib/libvulkan.so.1"):
                if os.path.exists(lib):
                    vulkan_ok = True
                    break
        # libvulkan alone is only the loader: the card needs Mesa's RADV driver (an ICD file) too.
        vulkan_icd = vulkan_amd_icd_present()

        rocm_ver = ""
        rocm_sys = False
        if os.path.isfile("/opt/rocm/.info/version"):
            try:
                with open("/opt/rocm/.info/version", encoding="utf-8") as f:
                    rocm_ver = parse_amd_rocm_version(f.read())
                rocm_sys = True
            except OSError:
                pass
        if (not rocm_ver or not gfx_target) and _which("rocminfo"):
            rc, out, _ = _run(["rocminfo"])
            if rc == 0 and "gfx" in out.lower():
                rocm_sys = True   # the version is unknown here: rocminfo doesn't print it
                gfx_target = gfx_target or parse_amd_gfx_target(out)

        rocm_bundled = any(
            "rocm" in d for d in hostos.bundled_runtime_lib_dirs()
        )
        kfd_ok = os.path.exists(_DEV_KFD) and os.access(_DEV_KFD, os.R_OK | os.W_OK)
        dri_ok = False
        try:
            for dev in os.listdir(_DEV_DRI):
                if dev.startswith("renderD") and os.access(os.path.join(_DEV_DRI, dev), os.R_OK | os.W_OK):
                    dri_ok = True
                    break
        except OSError:
            pass
        access = amd_device_access()

        if amd_vram_gb >= 4.0 or amd_apu:
            ram_gb = sysinfo["ram_gb"]
            gpu_name = vk_name or sysfs_name or "AMD Radeon GPU"
            backend_tag = f"ROCm {rocm_ver}" if rocm_ver else ("ROCm" if rocm_sys else ("Bundled ROCm + Vulkan" if rocm_bundled else "Vulkan"))
            if gfx_target:
                backend_tag = f"{backend_tag}, {gfx_target}"
            sys_ram = round(min(6.0, max(3.0, ram_gb * 0.12)), 1)
            if amd_apu:
                # Shared memory: the GPU can address about as much as the kernel's GTT allows (half
                # the RAM by default), and it is the same RAM the system uses.
                shown_gb = round(min(amd_gtt_gb, ram_gb), 1)
                pools = [{"id": "main", "label": "Shared memory", "gb": shown_gb, "sys": sys_ram}]
                desc = f"{gpu_name}, {int(round(shown_gb))} GB shared ({backend_tag})"
            else:
                shown_gb = amd_vram_gb
                pools = [
                    {"id": "vram", "label": "GPU memory", "gb": amd_vram_gb, "sys": 0.8},
                    {"id": "ram", "label": "System RAM", "gb": ram_gb, "sys": sys_ram},
                ]
                desc = f"{gpu_name}, {int(round(amd_vram_gb))} GB ({backend_tag})"
            return {
                "accel": "rocm",
                "gpu_desc": desc,
                "gpus": [{"vendor": "amd", "name": gpu_name, "vram_gb": shown_gb, "gfx": gfx_target}],
                "pools": pools,
                "llama_target": "linux-vulkan",
                "torch": f"PyTorch for ROCm {rocm_ver or '7.2'}",
                "rocm_found": bool(rocm_sys or rocm_bundled),
                "rocm_version": rocm_ver or ("bundled" if (rocm_bundled and not rocm_sys) else ""),
                "gpu_info": {
                    "vendor": "amd",
                    "name": gpu_name,
                    "vram_gb": shown_gb,
                    "gfx_target": gfx_target,
                    "rocm_version": rocm_ver,
                    "rocm_bundled": rocm_bundled,
                    "apu": amd_apu,
                    "kfd_ok": kfd_ok,
                    "dri_ok": dri_ok,
                    "vulkan_ok": vulkan_ok,
                    "vulkan_icd": vulkan_icd,
                    "access": access,
                },
            }

    # 4. Windows non-NVIDIA (AMD/Vulkan via WMI)
    if os_kind == "windows":
        rc, out, _ = _run([
            "powershell", "-NoProfile", "-Command",
            "Get-CimInstance Win32_VideoController | Select-Object Name,AdapterRAM | ConvertTo-Json"
        ], timeout=4)
        if rc == 0 and out:
            wgpus = [g for g in parse_windows_wmi_gpus(out) if g["vendor"] == "amd" and g["vram_gb"] >= 4.0]
            if wgpus:
                best = max(wgpus, key=lambda x: x["vram_gb"])
                ram_gb = sysinfo["ram_gb"]
                sys_ram = round(min(6.0, max(3.0, ram_gb * 0.12)), 1)
                return {
                    "accel": "cpu",
                    "gpu_desc": f"{best['name']}, {int(round(best['vram_gb']))}{'+' if best.get('vram_capped') else ''} GB (Vulkan)",
                    "gpus": wgpus,
                    "pools": [
                        {"id": "vram", "label": "GPU memory", "gb": best["vram_gb"], "sys": 0.8},
                        {"id": "ram", "label": "System RAM", "gb": ram_gb, "sys": sys_ram},
                    ],
                    "llama_target": "win-vulkan",
                    "torch": "PyTorch for CPU",
                    "rocm_found": False,
                    "rocm_version": "",
                    "gpu_info": {"vendor": "amd", "name": best["name"], "vram_gb": best["vram_gb"]},
                }

    # 5. CPU fallback (Intel Mac, Linux CPU, Windows CPU)
    target = cpu_llama_target(os_kind, arch)
    ram_gb = sysinfo["ram_gb"]
    sys_ram = round(min(5.0, max(cpu_sys_reserve_floor(os_kind, has_graphical_session()), ram_gb * 0.2)), 1)
    return {
        "accel": "cpu",
        "gpu_desc": "Integrated or none (models run on the processor)",
        "gpus": [],
        "pools": [{"id": "ram", "label": "System RAM", "gb": ram_gb, "sys": sys_ram}],
        "llama_target": target,
        "torch": "PyTorch for CPU",
        "rocm_found": False,
        "rocm_version": "",
        "gpu_info": {"vendor": "cpu", "name": "CPU"},
    }


# ------------------------------------------------------------------ installed tools and services
#
# Each _tool_* function probes one tool and returns (has, details, found) fragments. probe_tools()
# runs them concurrently and merges the fragments in _TOOL_ORDER, so the result is identical to the
# old sequential probe (same keys, same dict insertion order, same found[] order).

# Loopback services answer in a couple of milliseconds or refuse at once; a short timeout keeps a
# wedged port from stalling the whole probe.
_LOOPBACK_TIMEOUT = 0.3
_MAX_WORKERS = 8


class _SerialExecutor:
    """Executor stand-in that runs each task at submit() time (sequential reference mode)."""

    def submit(self, fn, *args, **kwargs):
        fut = concurrent.futures.Future()
        try:
            fut.set_result(fn(*args, **kwargs))
        except BaseException as e:  # noqa: BLE001 - re-raised by .result(), like a real executor
            fut.set_exception(e)
        return fut

    def shutdown(self, wait=True, cancel_futures=False):
        pass


def _executor(sequential=False, workers=_MAX_WORKERS):
    if sequential:
        return _SerialExecutor()
    return concurrent.futures.ThreadPoolExecutor(max_workers=workers, thread_name_prefix="hwprobe")


def _tool_ollama():
    ollama_data = _http_json("http://127.0.0.1:11434/api/tags", timeout=_LOOPBACK_TIMEOUT)
    ollama_tags = parse_ollama_tags(ollama_data)
    if ollama_data is None:
        return {}, {"ollama_tags": []}, []
    n = len(ollama_tags)
    return {"ollama": True}, {"ollama_tags": ollama_tags}, [{
        "ok": True,
        "k": "ollama",
        "t": "Ollama is running",
        "d": f"Port 11434, with {n} model{'s' if n != 1 else ''}" if n else "Port 11434, no models pulled yet",
    }]


def _tool_llama():
    llama_bin = _which("llama-server")
    llama_live = _http_json("http://127.0.0.1:8080/health", timeout=_LOOPBACK_TIMEOUT) is not None
    if llama_bin or llama_live:
        return {"llama": True}, {"llama_bin": llama_bin or ""}, [{
            "ok": True,
            "k": "llama",
            "t": "llama-server found",
            "d": "Running on port 8080" if llama_live else llama_bin,
        }]
    return {}, {}, [{"ok": False, "t": "No llama.cpp yet", "d": "Setup downloads it for you"}]


def _tool_comfy():
    comfy_stats = _http_json("http://127.0.0.1:8188/system_stats", timeout=_LOOPBACK_TIMEOUT)
    comfy_dir = os.path.join(os.path.expanduser("~"), "ComfyUI")
    comfy_exists = os.path.isfile(os.path.join(comfy_dir, "main.py"))
    if comfy_stats is not None:
        return {"comfy": True}, {"comfy_url": "http://127.0.0.1:8188"}, [{
            "ok": True,
            "k": "comfy",
            "t": "ComfyUI is running",
            "d": f"Port 8188{', installed in ~/ComfyUI' if comfy_exists else ''}",
        }]
    if comfy_exists:
        return {}, {"comfy_dir": comfy_dir}, []
    return {}, {}, []


def _tool_drawthings():
    """Draw Things CLI and Xcode/Swift (macOS Apple Silicon only); the two checks run side by side."""
    has, details, found = {}, {}, []

    def xcode():
        return bool(_which("swift")) and _run(["xcode-select", "-p"])[0] == 0

    with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:
        f_xcode = pool.submit(xcode)
        dt_bin = _which("draw-things-cli")
        if dt_bin:
            _, dt_v, _ = _run([dt_bin, "--version"])
            ver = parse_drawthings_version(dt_v)
            has["drawthings"] = True
            details["drawthings_bin"] = dt_bin
            details["drawthings_version"] = ver
            found.append({
                "ok": True,
                "k": "drawthings",
                "t": f"draw-things-cli{(' ' + ver) if ver else ''}",
                "d": f"Found at {dt_bin}",
            })
        else:
            found.append({
                "ok": False,
                "t": "No Draw Things CLI",
                "d": "Setup can install it for images",
            })
        if f_xcode.result():
            has["xcode"] = True
    return has, details, found


def _tool_node():
    node_bin = _which("node", hostos.node_dirs())
    node_info = None
    if node_bin:
        rc, out, _ = _run([node_bin, "-v"])
        if rc == 0:
            node_info = parse_node_version(out)
    if node_info and node_info["ok"]:
        return {"node": True}, {"node_version": node_info["version"]}, [{
            "ok": True,
            "k": "node",
            "t": f"Node.js {node_info['version']}",
            "d": "Ready for Code mode",
        }]
    return {}, {}, [{
        "ok": False,
        "k": "node",
        "t": f"Node.js {node_info['version']} (too old)" if node_info else "No Node.js",
        "d": "Setup bundles Node.js 22 automatically when Code mode is enabled",
        "fixT": "Node.js 22",
        "fixD": "Ready for Code mode",
    }]


def _tool_tailscale():
    ts_bin = _which("tailscale", ["/Applications/Tailscale.app/Contents/MacOS"])
    ts_info = {"installed": False, "logged_in": False, "dns_name": ""}
    if ts_bin:
        rc, out, _ = _run([ts_bin, "status", "--json"], timeout=2)
        if rc == 0 and out:
            try:
                ts_info = parse_tailscale_status(json.loads(out))
            except ValueError:
                pass
    if ts_info["logged_in"]:
        return {"tailscale": True}, {"tailscale": ts_info}, [{
            "ok": True,
            "k": "tailscale",
            "t": "Tailscale",
            "d": f"Signed in as {ts_info['dns_name']}",
        }]
    return {}, {"tailscale": ts_info}, []


def _docker_unix_socket():
    """The unix socket the `docker` CLI would talk to, resolved the way the CLI does (DOCKER_HOST,
    then DOCKER_CONTEXT / config.json currentContext, then /var/run/docker.sock). None when it
    can't be decided cheaply (Windows named pipes, tcp:// or ssh:// endpoints, unreadable config):
    the caller then falls back to `docker info`."""
    if sys.platform == "win32" or not hasattr(socket, "AF_UNIX"):
        return None
    host = os.environ.get("DOCKER_HOST", "").strip()
    if host:
        return host[len("unix://"):] if host.startswith("unix://") else None
    cfg_dir = os.environ.get("DOCKER_CONFIG") or os.path.join(os.path.expanduser("~"), ".docker")
    ctx = os.environ.get("DOCKER_CONTEXT", "").strip()
    if not ctx:
        try:
            with open(os.path.join(cfg_dir, "config.json"), encoding="utf-8") as f:
                ctx = str(json.load(f).get("currentContext") or "")
        except FileNotFoundError:
            ctx = ""
        except (OSError, ValueError, AttributeError):
            return None
    if ctx and ctx != "default":
        meta = os.path.join(cfg_dir, "contexts", "meta", hashlib.sha256(ctx.encode()).hexdigest(), "meta.json")
        try:
            with open(meta, encoding="utf-8") as f:
                endpoint = json.load(f)["Endpoints"]["docker"]["Host"]
        except (OSError, ValueError, KeyError, TypeError):
            return None
        return endpoint[len("unix://"):] if isinstance(endpoint, str) and endpoint.startswith("unix://") else None
    return "/var/run/docker.sock"


def _docker_socket_version(timeout=2.0):
    """Ask the Docker daemon for its version straight over its unix socket (a few ms, versus
    ~300-400 ms for `docker info` on Docker Desktop). Returns the version string, "" when the daemon
    is definitely not reachable, or None when undecided (use the CLI)."""
    path = _docker_unix_socket()
    if path is None:
        return None
    if not os.path.exists(path):
        return ""
    s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    s.settimeout(timeout)
    try:
        s.connect(path)
        s.sendall(b"GET /version HTTP/1.0\r\nHost: docker\r\n\r\n")
        chunks = []
        while True:
            b = s.recv(65536)
            if not b:
                break
            chunks.append(b)
    except OSError:
        return ""
    finally:
        s.close()
    head, _, body = b"".join(chunks).partition(b"\r\n\r\n")
    status = head.split(b"\r\n", 1)[0].split()
    if len(status) < 2 or status[1] != b"200":
        return ""
    try:
        ver = json.loads(body.decode("utf-8", errors="replace")).get("Version")
    except (ValueError, AttributeError):
        return None
    return ver.strip() if isinstance(ver, str) and ver.strip() else None


def _tool_docker():
    docker_bin = _which("docker")
    docker_ok = False
    docker_ver = ""
    if docker_bin:
        sock_ver = _docker_socket_version()
        if sock_ver is None:
            rc, out, _ = _run([docker_bin, "info", "--format", "{{.ServerVersion}}"], timeout=2)
            if rc == 0 and out:
                docker_ok = True
                docker_ver = out.splitlines()[0].strip()
        elif sock_ver:
            docker_ok = True
            docker_ver = sock_ver
    if docker_ok:
        return {"docker": True}, {"docker_version": docker_ver}, [{
            "ok": True,
            "k": "docker",
            "t": f"Docker {docker_ver}",
            "d": "Setup can run SearXNG search in it",
        }]
    return {}, {}, [{
        "ok": False,
        "k": "docker",
        "t": "No Docker",
        "d": "Only needed to run SearXNG web search here",
        "fixT": "Docker",
        "fixD": "Setup can run SearXNG search in it",
    }]


def _tool_claude():
    claude_bin = _which("claude", [os.path.expanduser("~/.local/bin"), "/opt/homebrew/bin", "/usr/local/bin"])
    ver = ""
    if claude_bin:
        rc, out, _ = _run([claude_bin, "--version"], timeout=2)
        if rc == 0 and out:
            ver = out.splitlines()[0].strip()[:40]
    if claude_bin:
        return {"claude": True}, {"claude_bin": claude_bin, "claude_version": ver}, [{
            "ok": True,
            "k": "claude",
            "t": f"Claude Code {ver}" if ver else "Claude Code",
            "d": "Default coding harness ready",
        }]
    return {}, {}, [{
        "ok": False,
        "k": "claude",
        "t": "No Claude Code",
        "d": "Setup can install Claude Code automatically when Code mode is enabled",
        "fixT": "Claude Code",
        "fixD": "Default coding harness ready",
    }]


_TOOL_FNS = {
    "ollama": _tool_ollama,
    "llama": _tool_llama,
    "comfy": _tool_comfy,
    "drawthings": _tool_drawthings,
    "node": _tool_node,
    "claude": _tool_claude,
    "tailscale": _tool_tailscale,
    "docker": _tool_docker,
}
# Merge order (matches the original sequential probe). "rocm" is computed inline, without I/O.
_TOOL_ORDER = ("ollama", "llama", "comfy", "drawthings", "rocm", "node", "claude", "tailscale", "docker")
# Submission order: slowest first so they start before the quick loopback pings.
_TOOL_SUBMIT_ORDER = ("docker", "node", "claude", "drawthings", "tailscale", "comfy", "ollama", "llama")


def _wants_drawthings(accel, os_kind):
    return os_kind == "mac" and accel == "mac"


def _start_tool_probes(pool, with_drawthings):
    """Submit the I/O-bound tool probes to `pool`; returns {name: Future}."""
    futs = {}
    for name in _TOOL_SUBMIT_ORDER:
        if name == "drawthings" and not with_drawthings:
            continue
        futs[name] = pool.submit(lambda n=name: _TOOL_FNS[n]())
    return futs


def amd_found_items(gpu_info):
    """`found` entries for the AMD-on-Linux things a first run trips over: the GPU device files and the
    Vulkan driver. Empty when everything is in place."""
    gi = gpu_info or {}
    items = []
    acc = gi.get("access")
    if acc and not acc.get("ok"):
        if acc.get("relogin"):
            items.append({"ok": False, "k": "amd-groups", "t": "Restart to use the graphics card",
                          "d": "You were added to the groups that own the GPU, but this login started earlier. "
                               "Restart the computer, then run setup again"})
        else:
            items.append({"ok": False, "k": "amd-groups", "t": "Not allowed to use the graphics card",
                          "d": f"Run this once in a terminal: {acc.get('fix', 'sudo usermod -aG render,video $USER')}  "
                               "Then restart the computer. Shiel never runs sudo itself"})
    if gi.get("vendor") == "amd" and gi.get("vulkan_icd") is False:
        items.append({"ok": False, "k": "amd-vulkan", "t": "No Vulkan driver for the graphics card",
                      "d": "Run: sudo apt install -y mesa-vulkan-drivers libvulkan1"})
    return items


def probe_tools(accel="cpu", os_kind="linux", rocm_found=False, rocm_version="", _prefetched=None,
                _sequential=False, gpu_info=None):
    """Probe already-installed tools and local services.

    `_prefetched` maps tool names to Futures already started by probe_machine(); anything missing is
    probed here, concurrently unless `_sequential`."""
    futs = dict(_prefetched or {})
    want_dt = _wants_drawthings(accel, os_kind)
    missing = [n for n in _TOOL_SUBMIT_ORDER if n not in futs and (n != "drawthings" or want_dt)]
    pool = _executor(_sequential, workers=max(1, len(missing))) if missing else None
    try:
        if pool is not None:
            for n in missing:
                futs[n] = pool.submit(lambda n=n: _TOOL_FNS[n]())

        has, details, found = {}, {}, []
        for name in _TOOL_ORDER:
            if name == "rocm":
                if accel != "rocm":
                    continue
                if rocm_found:
                    h, d, f = {"rocm": True}, {}, [{
                        "ok": True,
                        "k": "rocm",
                        "t": f"ROCm {rocm_version}".strip() if rocm_version != "bundled" else "ROCm (bundled)",
                        "d": "Image generation can use the GPU",
                    }]
                else:
                    h, d, f = {}, {}, [{
                        "ok": False,
                        "k": "rocm",
                        "t": "No ROCm",
                        "d": "Image generation on this GPU needs it",
                        "fixT": "ROCm",
                        "fixD": "Image generation can use the GPU",
                    }]
            elif name == "drawthings" and not want_dt:
                continue
            else:
                h, d, f = futs[name].result()
            has.update(h)
            details.update(d)
            found.extend(f)
    finally:
        if pool is not None:
            pool.shutdown(wait=True)

    if accel == "rocm" and os_kind == "linux":
        found.extend(amd_found_items(gpu_info))

    # CPU-only note
    if accel == "cpu":
        found.insert(0, {"ok": False, "t": "No GPU for models", "d": "Models run on the processor"})

    return has, details, found


# ------------------------------------------------------------------ local GGUF caches (reuse weights)

_GGUF_MAX_FILES = 400       # stop after this many results
_GGUF_MAX_ENTRIES = 5000    # directory entries visited across all caches
_OLLAMA_MODEL_MT = "application/vnd.ollama.image.model"
_OLLAMA_PROJECTOR_MT = "application/vnd.ollama.image.projector"

_QUANT_RE = re.compile(
    r"(?<![A-Za-z0-9])("
    r"IQ[1-4]_(?:XXS|XS|NL|S|M)"
    r"|Q[2-8]_K_(?:XXL|XL|S|M|L)"
    r"|Q[2-8]_K"
    r"|Q[4-8]_[01]"
    r"|TQ[12]_0|MXFP4"
    r"|BF16|FP16|F16|FP32|F32"
    r")(?![A-Za-z0-9])",
    re.I,
)


def parse_gguf_quant(name):
    """Upper-case quant tag from a GGUF file name or Ollama tag ("Q4_K_M", "IQ4_XS", "BF16"...), or ""."""
    m = _QUANT_RE.search(name or "")
    if not m:
        return ""
    q = m.group(1).upper()
    return {"FP16": "F16", "FP32": "F32"}.get(q, q)


def _is_mmproj(name):
    return "mmproj" in (name or "").lower()


class _ScanBudget:
    def __init__(self, max_entries, max_files):
        self.entries = max_entries
        self.files = max_files

    def take_entry(self):
        self.entries -= 1
        return self.entries >= 0


def _scandir(path, budget):
    """Sorted directory entries, within the shared budget; [] on any error."""
    try:
        with os.scandir(path) as it:
            out = []
            for e in it:
                if not budget.take_entry():
                    break
                out.append(e)
    except OSError:
        return []
    out.sort(key=lambda e: e.name)
    return out


def _gguf_record(path, name, file, source, repo, size=None):
    real = os.path.realpath(path)
    if size is None:
        try:
            size = os.stat(real).st_size
        except OSError:
            return None
    return {
        "path": real,
        "name": name,
        "file": file,
        "sizeBytes": int(size),
        "source": source,
        "repo": repo,
        "quant": parse_gguf_quant(file),
        "isMmproj": _is_mmproj(file),
    }


def _has_gguf_magic(path):
    try:
        with open(path, "rb") as f:
            return f.read(4) == b"GGUF"
    except OSError:
        return False


def _scan_ollama(root, budget):
    out = []
    manifests = os.path.join(root, "manifests")
    blobs = os.path.join(root, "blobs")
    # manifests/<registry>/<namespace>/<model>/<tag>
    for reg in _scandir(manifests, budget):
        if not reg.is_dir():
            continue
        for ns in _scandir(reg.path, budget):
            if not ns.is_dir():
                continue
            for model in _scandir(ns.path, budget):
                if not model.is_dir():
                    continue
                for tag in _scandir(model.path, budget):
                    if budget.files <= 0:
                        return out
                    if not tag.is_file():
                        continue
                    try:
                        if tag.stat().st_size > 1 << 20:
                            continue
                        with open(tag.path, encoding="utf-8") as f:
                            manifest = json.load(f)
                    except (OSError, ValueError):
                        continue
                    if not isinstance(manifest, dict):
                        continue
                    if reg.name == "registry.ollama.ai":
                        display = model.name if ns.name == "library" else f"{ns.name}/{model.name}"
                        repo = ""
                    else:
                        display = f"{reg.name}/{ns.name}/{model.name}"
                        repo = f"{ns.name}/{model.name}" if reg.name in ("hf.co", "huggingface.co") else ""
                    quant = parse_gguf_quant(tag.name)
                    if not quant:
                        quant = _ollama_config_quant(manifest, blobs)
                    for layer in manifest.get("layers") or []:
                        if not isinstance(layer, dict):
                            continue
                        mt = layer.get("mediaType")
                        if mt not in (_OLLAMA_MODEL_MT, _OLLAMA_PROJECTOR_MT):
                            continue
                        digest = str(layer.get("digest") or "")
                        if not re.fullmatch(r"sha256[:-][0-9a-fA-F]{64}", digest):
                            continue
                        blob = os.path.join(blobs, "sha256-" + digest[7:])
                        if not _has_gguf_magic(blob):
                            continue
                        proj = mt == _OLLAMA_PROJECTOR_MT
                        file = f"{model.name}-{tag.name}{'-mmproj' if proj else ''}.gguf"
                        rec = _gguf_record(blob, f"{display}:{tag.name}", file, "ollama", repo)
                        if rec is None:
                            continue
                        rec["quant"] = "" if proj else quant
                        rec["isMmproj"] = proj
                        out.append(rec)
                        budget.files -= 1
    return out


def _ollama_config_quant(manifest, blobs):
    """Ollama's small config blob records the weights' file_type (e.g. "Q4_K_M")."""
    cfg = manifest.get("config")
    digest = str(cfg.get("digest") or "") if isinstance(cfg, dict) else ""
    if not re.fullmatch(r"sha256[:-][0-9a-fA-F]{64}", digest):
        return ""
    path = os.path.join(blobs, "sha256-" + digest[7:])
    try:
        if os.path.getsize(path) > 1 << 16:
            return ""
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, ValueError):
        return ""
    return parse_gguf_quant(str(data.get("file_type") or "")) if isinstance(data, dict) else ""


def _walk_gguf(root, budget, max_depth):
    """Yield (path, relative_parts) of *.gguf files under root, depth-limited and sorted."""
    stack = [(root, ())]
    while stack:
        d, rel = stack.pop()
        dirs = []
        for e in _scandir(d, budget):
            if e.name.startswith("."):
                continue
            try:
                if e.is_dir():
                    if len(rel) + 1 < max_depth:
                        dirs.append((e.path, rel + (e.name,)))
                elif e.name.lower().endswith(".gguf"):
                    yield e.path, rel + (e.name,)
            except OSError:
                continue
        stack.extend(reversed(dirs))


def _scan_lmstudio(root, budget):
    # <root>/<publisher>/<repo>/<file>.gguf (a few releases nest one level deeper)
    out = []
    for path, parts in _walk_gguf(root, budget, max_depth=4):
        if budget.files <= 0:
            break
        if len(parts) < 3:
            continue
        file = parts[-1]
        rec = _gguf_record(path, file[:-5], file, "lmstudio", f"{parts[0]}/{parts[1]}")
        if rec is not None:
            out.append(rec)
            budget.files -= 1
    return out


def _scan_hf(hub, budget):
    # <hub>/models--<org>--<repo>/snapshots/<rev>/[subdir/]<file>.gguf -> symlinks into blobs/
    out = []
    for repo_dir in _scandir(hub, budget):
        if not repo_dir.name.startswith("models--"):
            continue
        org_repo = repo_dir.name[len("models--"):].split("--", 1)
        repo = "/".join(org_repo) if len(org_repo) == 2 else org_repo[0]
        for snap in _scandir(os.path.join(repo_dir.path, "snapshots"), budget):
            for path, parts in _walk_gguf(snap.path, budget, max_depth=3):
                if budget.files <= 0:
                    return out
                file = parts[-1]
                rec = _gguf_record(path, file[:-5], file, "hf", repo)  # stat follows the symlink
                if rec is not None:
                    out.append(rec)
                    budget.files -= 1
    return out


def _gguf_roots():
    home = os.path.expanduser("~")
    env = os.environ
    ollama = env.get("OLLAMA_MODELS") or os.path.join(home, ".ollama", "models")
    lmstudio = [os.path.join(home, ".lmstudio", "models"), os.path.join(home, ".cache", "lm-studio", "models")]
    if env.get("HF_HUB_CACHE"):
        hf = env["HF_HUB_CACHE"]
    elif env.get("HF_HOME"):
        hf = os.path.join(env["HF_HOME"], "hub")
    elif env.get("XDG_CACHE_HOME"):
        hf = os.path.join(env["XDG_CACHE_HOME"], "huggingface", "hub")
    else:
        hf = os.path.join(home, ".cache", "huggingface", "hub")
    return ollama, lmstudio, hf


def scan_local_gguf(max_files=_GGUF_MAX_FILES, max_entries=_GGUF_MAX_ENTRIES):
    """Find GGUF weights other apps already downloaded (Ollama, LM Studio, Hugging Face cache) so
    setup can reuse them instead of downloading again. Bounded, never raises.

    Returns [{"path", "name", "file", "sizeBytes", "source", "repo", "quant", "isMmproj"}] sorted by
    source then name; duplicate real paths are listed once."""
    out = []
    budget = _ScanBudget(max_entries, max_files)
    try:
        ollama, lmstudio, hf = _gguf_roots()
        scans = [(_scan_ollama, ollama)] + [(_scan_lmstudio, r) for r in lmstudio] + [(_scan_hf, hf)]
        for fn, root in scans:
            try:
                if os.path.isdir(root):
                    out.extend(fn(root, budget))
            except Exception:  # noqa: BLE001 - one odd cache must not hide the others
                continue
        seen, uniq = set(), []
        for rec in out:
            if rec["path"] in seen:
                continue
            seen.add(rec["path"])
            uniq.append(rec)
        uniq.sort(key=lambda r: (r["source"], r["name"].lower(), r["name"], r["path"]))
        return uniq
    except Exception:  # noqa: BLE001
        return []


def scan_found_engines(catalog=None):
    """Engines already installed on this computer (llama.cpp, Radiance, Strata), checked but not yet matched to
    this machine (engine_scan.scan_engines). Never raises; [] on any failure or when SHIEL_NO_ENGINE_SCAN is set."""
    if os.environ.get("SHIEL_NO_ENGINE_SCAN"):
        return []
    try:
        import engine_scan
        return engine_scan.scan_engines(catalog, app_dir=os.path.dirname(os.path.abspath(__file__)))
    except Exception:  # noqa: BLE001
        return []


def scan_omlx(catalog=None, os_kind="", arch=""):
    """The oMLX on this computer (engine_scan.find_omlx), only on macOS Apple Silicon where Shiel can use it.
    {"found": False, ...} elsewhere, when it is not installed, or when SHIEL_NO_ENGINE_SCAN is set. Never raises."""
    empty = {"found": False, "ok": False, "path": "", "version": "", "source": "", "reason": ""}
    if os_kind != "mac" or arch != "arm64" or os.environ.get("SHIEL_NO_ENGINE_SCAN"):
        return empty
    try:
        import engine_scan
        return engine_scan.find_omlx(catalog, app_dir=os.path.dirname(os.path.abspath(__file__)))
    except Exception:  # noqa: BLE001
        return empty


def assess_found_engines(found, probe, catalog=None):
    """`found` with ok/reason settled for this machine: the backend it runs on must be one the plan needs."""
    try:
        import engine_scan
        return engine_scan.assess_for_host(found, probe, catalog)
    except Exception:  # noqa: BLE001
        return []


# Memory bandwidth of Apple Silicon, GB/s, by chip name. Decode speed follows it, so it lets setup tell a
# 16 GB Mac that runs Gemma 4 12B at a usable speed from one that doesn't (catalog "recommend").
# A chip not listed (or a name that doesn't parse) gives no reading, and setup falls back to the safe pick.
_APPLE_BANDWIDTH_GBS = {
    ("m1", ""): 68, ("m1", "pro"): 200, ("m1", "max"): 400, ("m1", "ultra"): 800,
    ("m2", ""): 100, ("m2", "pro"): 200, ("m2", "max"): 400, ("m2", "ultra"): 800,
    ("m3", ""): 100, ("m3", "pro"): 150, ("m3", "ultra"): 800,
    ("m4", ""): 120, ("m4", "pro"): 273,
}


def apple_bandwidth_gbs(chip, gpu_cores=None):
    """Memory bandwidth in GB/s of an Apple Silicon chip ("Apple M1 Max"), or None when unknown.
    The M3 Max and M4 Max come in two bandwidth bins, told apart by their GPU core count."""
    m = re.search(r"\bM(\d)(?:\s+(Pro|Max|Ultra))?\b", str(chip or ""), re.I)
    if not m:
        return None
    gen, tier = f"m{m.group(1)}", (m.group(2) or "").lower()
    if (gen, tier) == ("m3", "max"):
        return 400 if (gpu_cores or 0) >= 40 else 300 if gpu_cores else None
    if (gen, tier) == ("m4", "max"):
        return 546 if (gpu_cores or 0) >= 40 else 410 if gpu_cores else None
    return _APPLE_BANDWIDTH_GBS.get((gen, tier))


def _mid_model(probe, catalog):
    """The 16 GB-class pick: Qwen3.5 9B, or Gemma 4 12B when this computer's memory bandwidth is known and
    the catalog's speed floor is met (setup_plan.ranked_models)."""
    try:
        import setup_plan
        ids = [m["id"] for m in setup_plan.ranked_models(probe, catalog or load_catalog())]
        return next(i for i in ids if i in ("qwen3.5-9b", "gemma-4-12b"))
    except Exception:  # noqa: BLE001
        return "qwen3.5-9b"


def recommend_defaults(probe, catalog=None):
    """Pick sensible, safe one-click defaults tailored to the probed hardware."""
    accel = probe["accel"]
    pools = probe["pools"]
    has = probe.get("has") or {}
    vram = next((p["gb"] for p in pools if p["id"] == "vram"), 0.0)
    main = next((p["gb"] for p in pools if p["id"] == "main"), 0.0)
    ram = next((p["gb"] for p in pools if p["id"] == "ram"), main)

    comfy_def = "existing" if has.get("comfy") else "install"
    if accel == "mac":
        if main >= 48:
            return {"model": "qwen4-35b-a3b", "ctx": 128, "parallel": 2, "images": ["wai", "flux2"], "comfy": comfy_def}
        if main >= 28:
            return {"model": "gemma-4-26b-a4b", "ctx": 64, "parallel": 2, "images": [], "comfy": comfy_def}
        if main >= 14:
            return {"model": _mid_model(probe, catalog), "ctx": 32, "parallel": 1, "images": [], "comfy": comfy_def}
        return {"model": "gemma-4-e4b", "ctx": 16, "parallel": 1, "images": [], "comfy": comfy_def}

    if accel == "rocm" and not vram and main:
        # An AMD APU: the model lives in shared memory like on a Mac, but no images by default.
        if main >= 48:
            return {"model": "qwen4-35b-a3b", "ctx": 64, "parallel": 2, "images": [], "comfy": comfy_def}
        if main >= 28:
            return {"model": "gemma-4-26b-a4b", "ctx": 64, "parallel": 2, "images": [], "comfy": comfy_def}
        if main >= 12:
            return {"model": _mid_model(probe, catalog), "ctx": 32, "parallel": 1, "images": [], "comfy": comfy_def}
        return {"model": "gemma-4-e4b", "ctx": 16, "parallel": 1, "images": [], "comfy": comfy_def}

    if accel in ("cuda", "rocm"):
        if vram >= 20:
            imgs = ["wai", "flux2"] if (accel == "cuda" and vram >= 24) else (["wai"] if (accel == "cuda" or has.get("rocm")) else [])
            return {
                "model": "qwen4-35b-a3b" if (vram + ram >= 48) else "gemma-4-26b-a4b",
                "ctx": 64,
                "parallel": 2,
                "images": imgs,
                "comfy": "existing" if has.get("comfy") else "install",
            }
        if vram >= 10:
            imgs = ["wai"] if (accel == "cuda" or has.get("rocm")) else []
            return {
                "model": _mid_model(probe, catalog),
                "ctx": 32,
                "parallel": 1,
                "images": imgs,
                "comfy": "existing" if has.get("comfy") else "install",
            }
        return {"model": "gemma-4-e4b", "ctx": 16, "parallel": 1, "images": [], "comfy": "install"}

    # CPU only: the 4B model answers fastest, and there is no GPU to hide a bigger one's cost.
    return {"model": "qwen3.5-4b", "ctx": 16, "parallel": 1, "images": [], "comfy": "install"}


def _paths_and_service(os_kind):
    if os_kind == "mac":
        return (
            "launchd agent",
            "~/Library/LaunchAgents/local.shiel.app.plist",
            [
                ["Settings", "~/.config/shiel"],
                ["App and data", "~/.local/share/shiel-app"],
                ["Models", "~/.local/share/shiel-app/models"],
                ["Logs", "~/Library/Logs/shiel"],
            ],
        )
    if os_kind == "windows":
        return (
            "sign-in task",
            r"Task Scheduler \ Shiel",
            [
                ["Settings", r"%APPDATA%\shiel"],
                ["App and data", r"%LOCALAPPDATA%\Shiel\app"],
                ["Models", r"%LOCALAPPDATA%\Shiel\models"],
                ["Logs", r"%LOCALAPPDATA%\Shiel\logs"],
            ],
        )
    return (
        "systemd user unit",
        "~/.config/systemd/user/shiel-app.service",
        [
            ["Settings", "~/.config/shiel"],
            ["App and data", "~/.local/share/shiel-app"],
            ["Models", "~/.local/share/shiel-app/models"],
            ["Logs", "journalctl --user -u shiel-app"],
        ],
    )


def _fmt_disk(gb):
    return f"{gb / 1000:.1f} TB" if gb >= 1000 else f"{int(round(gb))} GB"


class _LazySysinfo:
    """sysinfo for _probe_gpu() while _os_and_cpu() is still running: os_kind and arch are known up
    front, anything else (ram_gb) waits for the real probe."""

    def __init__(self, os_kind, arch, future):
        self._fixed = {"os_kind": os_kind, "arch": arch}
        self._future = future

    def __getitem__(self, key):
        if key in self._fixed:
            return self._fixed[key]
        return self._future.result()[key]


def probe_machine(catalog=None, _sequential=False, disk_path=None):
    """Probe the computer; never raises. `disk_path` is the folder the downloads go to: its volume's
    free space is reported as `disk` (default: the home folder). An unexpected failure returns `_fallback_probe`, so the
    setup page still loads and Express picks a small model."""
    try:
        return _probe_machine(catalog, _sequential, disk_path)
    except Exception as e:
        return _fallback_probe(catalog, e)


def _fallback_probe(catalog=None, err=None):
    """Minimal safe probe (8 GB, no accelerator, nothing installed) with the keys setup_plan reads."""
    try:
        cat = catalog or load_catalog()
    except Exception:
        cat = {"llama_cpp": {"targets": {}}}
    try:
        os_kind, arch = _os_kind_arch()
    except Exception:
        os_kind, arch = "linux", "x64"
    if os_kind == "mac":
        target = "mac-arm64" if arch == "arm64" else "mac-x64"
    elif os_kind == "windows":
        target = "win-cpu"
    else:
        target = cpu_llama_target(os_kind, arch)
    accel = "mac" if target == "mac-arm64" else "cpu"
    sys_gb = round(min(8.0, max(3.5, _RAM_FALLBACK_GB * 0.14)), 1) if accel == "mac" else 3.0
    pool = ({"id": "main", "label": "Unified memory"} if accel == "mac" else {"id": "ram", "label": "System RAM"})
    pools = [dict(pool, gb=_RAM_FALLBACK_GB, sys=sys_gb)]
    info = ((cat.get("llama_cpp") or {}).get("targets") or {}).get(target) or {"label": target, "mb": 35}
    try:
        svc, svc_path, paths = _paths_and_service(os_kind)
    except Exception:
        svc, svc_path, paths = "", "", []
    probe = {
        "name": "This computer", "os": os_kind, "osKind": os_kind, "arch": arch, "host": "localhost", "ip": "",
        "facts": [["Memory", RAM_UNKNOWN_NOTE]], "pools": pools, "disk": 0.0, "diskLabel": "",
        "found": [], "has": {}, "details": {}, "accel": accel, "gpuInfo": {}, "glibc": "",
        "llamaTarget": target, "llama": {"build": info.get("label", target), "mb": info.get("mb", 35)},
        "torch": "", "svc": svc, "svcPath": svc_path, "paths": paths,
        "ollamaTags": [], "tailscaleDns": "", "localGguf": [],
        "ramKnown": False, "probeError": f"{type(err).__name__}: {err}" if err else "",
    }
    probe["defaults"] = recommend_defaults(probe, cat)
    return probe


def _probe_machine(catalog=None, _sequential=False, disk_path=None):
    """Run a complete probe of the local computer and return a JSON-serializable dict.

    Independent probes run concurrently; `_sequential=True` runs the same steps one at a time in
    submission order (reference mode for tests and timing comparisons)."""
    cat = catalog or load_catalog()
    os_kind, arch = _os_kind_arch()
    pool = _executor(_sequential)
    try:
        f_sys = pool.submit(_os_and_cpu)
        f_gpu = pool.submit(_probe_gpu, _LazySysinfo(os_kind, arch, f_sys))
        # Apple Silicon always takes the "mac" accelerator branch, so the Draw Things probe can start
        # before the GPU probe has finished; elsewhere it isn't wanted at all.
        tool_futs = _start_tool_probes(pool, with_drawthings=_wants_drawthings(
            "mac" if (os_kind == "mac" and arch == "arm64") else "", os_kind))
        f_gguf = pool.submit(scan_local_gguf)
        f_engines = pool.submit(scan_found_engines, cat)
        f_omlx = pool.submit(scan_omlx, cat, os_kind, arch)
        disk_gb, disk_label = _disk_free(disk_path)
        lan_ip = _lan_ip()
        sysinfo = f_sys.result()
        gpu = f_gpu.result()
        has, details, found = probe_tools(
            accel=gpu["accel"],
            os_kind=sysinfo["os_kind"],
            rocm_found=gpu["rocm_found"],
            rocm_version=gpu["rocm_version"],
            gpu_info=gpu.get("gpu_info"),
            _prefetched=tool_futs,
            _sequential=_sequential,
        )
        local_gguf = f_gguf.result()
        found_engines = f_engines.result()
        omlx = f_omlx.result()
    finally:
        pool.shutdown(wait=True)
    svc, svc_path, paths = _paths_and_service(sysinfo["os_kind"])
    target_info = cat["llama_cpp"]["targets"].get(gpu["llama_target"]) or {"label": gpu["llama_target"], "mb": 35}

    ram_label = (
        f"{int(round(sysinfo['ram_gb']))} GB, shared by CPU and GPU"
        if gpu["accel"] == "mac"
        else f"{int(round(sysinfo['ram_gb']))} GB RAM"
    )
    arch_pretty = "Apple Silicon" if (sysinfo["os_kind"] == "mac" and sysinfo["arch"] == "arm64") else sysinfo["arch"]
    facts = [
        ["System", f"{sysinfo['os_name']} ({arch_pretty})"],
        ["Processor", f"{sysinfo['cpu']}, {sysinfo['cores']} cores"],
        ["Memory", ram_label],
        ["Graphics", gpu["gpu_desc"]],
        ["Free disk", f"{_fmt_disk(disk_gb)} on {disk_label}"],
    ]
    if not sysinfo.get("ram_known", True):
        facts.append(["Memory note", RAM_UNKNOWN_NOTE])

    short_name = f"{sysinfo['cpu'].split('(')[0].strip()}, {int(round(sysinfo['ram_gb']))} GB"
    if gpu["gpus"] and gpu["accel"] != "mac":
        short_name = f"{gpu['gpus'][0]['name']}, {int(round(sysinfo['ram_gb']))} GB RAM"

    probe = {
        "name": short_name,
        "os": sysinfo["os_name"],
        "osKind": sysinfo["os_kind"],
        "arch": sysinfo["arch"],
        "host": sysinfo["host"],
        "ip": lan_ip,
        "facts": facts,
        "pools": gpu["pools"],
        "disk": disk_gb,
        "diskLabel": disk_label,
        "found": found,
        "has": has,
        "details": details,
        "accel": gpu["accel"],
        "gpuInfo": gpu.get("gpu_info") or {},
        "glibc": parse_glibc_version(),
        "llamaTarget": gpu["llama_target"],
        "llama": {"build": target_info["label"], "mb": target_info["mb"]},
        "torch": gpu["torch"],
        "svc": svc,
        "svcPath": svc_path,
        "paths": paths,
        "ollamaTags": details.get("ollama_tags") or [],
        "tailscaleDns": (details.get("tailscale") or {}).get("dns_name") or "",
        "localGguf": local_gguf,
        "ramKnown": bool(sysinfo.get("ram_known", True)),
    }
    if gpu["accel"] == "mac":
        bw = apple_bandwidth_gbs(sysinfo.get("cpu"), (gpu["gpus"][0] if gpu.get("gpus") else {}).get("cores"))
        if bw:
            probe["memBandwidthGBs"] = bw
    probe["foundEngines"] = assess_found_engines(found_engines, probe, cat)
    probe["omlx"] = omlx
    probe["defaults"] = recommend_defaults(probe, cat)
    return probe


if __name__ == "__main__":
    print(json.dumps(probe_machine(), indent=2))
