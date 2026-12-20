"""Computer telemetry for the admin dashboard's System tab: CPU, GPU, memory, network, disks.

Standard library only (macOS and Linux). One sampler thread per process keeps a short history in
memory, so the charts have something to draw the moment the tab opens:
  - every FAST_S seconds while someone has looked at the tab in the last VIEW_S seconds,
  - every SLOW_S seconds otherwise (cheap: a few small reads or short commands),
  - KEEP_S of history, lost on restart (nothing is written to disk).

Where the figures come from
  macOS  CPU: host_statistics(HOST_CPU_LOAD_INFO) via ctypes.  Memory: vm_stat + sysctl, counted the
         way Activity Monitor counts "Memory Used" (app + wired + compressed).  GPU: ioreg
         IOAccelerator (Device Utilization %, no sudo).  Network: netstat -ibn.  Disk I/O: ioreg
         IOBlockStorageDriver.  Space: statvfs on the data volume and /Volumes/*.
  Linux  /proc/stat, /proc/meminfo, /proc/net/dev, /proc/diskstats, /proc/mounts; GPU from
         nvidia-smi when it is installed, else an AMD card's gpu_busy_percent.
Anything a machine can't answer comes back as None, and the page leaves that figure out.
"""
import collections
import ctypes
import os
import platform
import re
import shutil
import socket
import subprocess
import threading
import time

import hostos

FAST_S = 5
SLOW_S = 30
VIEW_S = 120
KEEP_S = 24 * 3600
# history row: (t, cpu %, gpu %, memory used bytes, rx B/s, tx B/s, disk read B/s, disk write B/s,
#               then resident bytes of LLM servers, image engines and Shiel's own services; see process_memory())
FIELDS = ("t", "cpu", "gpu", "mem", "rx", "tx", "read", "write", "mem_llm", "mem_img", "mem_svc")
# interfaces that carry no traffic of their own (loopback, VPN tunnels, bridges, AirDrop, containers)
VIRTUAL_IF = re.compile(r"^(lo|utun|awdl|llw|bridge|gif|stf|anpi|ap\d|veth|docker|br-|virbr|vnet|tun|tap|wg|tailscale|zt|cni|flannel|cali|kube)")
REAL_FS = {"ext2", "ext3", "ext4", "xfs", "btrfs", "zfs", "f2fs", "jfs", "reiserfs", "vfat", "exfat", "ntfs",
           "ntfs3", "fuseblk", "apfs", "hfs", "bcachefs"}


def _run(args, timeout=3):
    try:
        return subprocess.run(args, capture_output=True, text=True, timeout=timeout,
                              env={**os.environ, "LC_ALL": "C"}).stdout
    except (OSError, subprocess.SubprocessError):
        return ""


# ------------------------------------------------------------------ CPU (cumulative ticks)
_mac_host = None


def cpu_ticks():
    """(busy, total) ticks since boot, or None."""
    global _mac_host
    if hostos.IS_MAC:
        try:
            lib = ctypes.CDLL("/usr/lib/libSystem.B.dylib")
            if _mac_host is None:
                lib.mach_host_self.restype = ctypes.c_uint
                _mac_host = lib.mach_host_self()   # once: each call takes a port right
            buf = (ctypes.c_uint * 4)()
            count = ctypes.c_uint(4)
            if lib.host_statistics(_mac_host, 3, buf, ctypes.byref(count)) != 0:   # HOST_CPU_LOAD_INFO
                return None
            user, system, idle, nice = buf
            return user + system + nice, user + system + idle + nice
        except (OSError, AttributeError):
            return None
    try:
        with open("/proc/stat") as f:
            parts = [int(x) for x in f.readline().split()[1:9]]
        idle = parts[3] + (parts[4] if len(parts) > 4 else 0)     # idle + iowait
        return sum(parts) - idle, sum(parts)
    except (OSError, ValueError, IndexError):
        return None


# ------------------------------------------------------------------ memory
def parse_vm_stat(text, total):
    page = int((re.search(r"page size of (\d+)", text) or [0, 16384])[1])
    v = {m[1].strip().strip('"').lower(): int(m[2]) for m in re.finditer(r"^(.+?):\s+(\d+)\.?$", text, re.M)}
    anon = v.get("anonymous pages", v.get("pages active", 0))
    purge = v.get("pages purgeable", 0)
    wired = v.get("pages wired down", 0)
    comp = v.get("pages occupied by compressor", 0)
    used = (max(0, anon - purge) + wired + comp) * page
    cached = (v.get("file-backed pages", 0) + purge) * page
    return {"total": total, "used": min(used, total) if total else used, "cached": cached,
            "wired": wired * page, "compressed": comp * page}


def parse_meminfo(text):
    v = {}
    for line in text.splitlines():
        k, _, rest = line.partition(":")
        try:
            v[k.strip()] = int(rest.split()[0]) * 1024
        except (ValueError, IndexError):
            pass
    total = v.get("MemTotal", 0)
    avail = v.get("MemAvailable", v.get("MemFree", 0) + v.get("Cached", 0))
    return {"total": total, "used": max(0, total - avail),
            "cached": v.get("Cached", 0) + v.get("Buffers", 0),
            "swap_total": v.get("SwapTotal", 0), "swap_used": max(0, v.get("SwapTotal", 0) - v.get("SwapFree", 0))}


def memory():
    if hostos.IS_MAC:
        try:
            total = int(_run(["sysctl", "-n", "hw.memsize"]).strip() or 0)
        except ValueError:
            total = 0
        out = parse_vm_stat(_run(["vm_stat"]), total)
        sw = _run(["sysctl", "-n", "vm.swapusage"])
        m = re.search(r"total = ([\d.]+)M\s+used = ([\d.]+)M", sw)
        if m:
            out["swap_total"], out["swap_used"] = int(float(m[1]) * 2**20), int(float(m[2]) * 2**20)
        return out
    try:
        with open("/proc/meminfo") as f:
            return parse_meminfo(f.read())
    except OSError:
        return None


# ------------------------------------------------------------------ memory by kind of process
APP_DIR = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
PROCESS_KINDS = ("llm", "img", "svc")
LLM_EXES = {"llama-server", "llama-cli", "ollama", "ollama_llama_server", "strata-server", "basalt", "radiance",
            "vllm", "lms"}
IMAGE_EXES = {"draw-things-cli", "Draw Things"}
_SVC_ARGS = re.compile(r"\bqwen\b.*\bserve\b|searx|cloudflared\b.*\btunnel\b")


def classify_process(exe, args, app_dir=APP_DIR):
    """'llm' (a language-model server), 'img' (an image engine), 'svc' (Shiel's own services: the web UI,
    API proxy, Code agents' server, web search, tunnel), or None for anything else."""
    base = os.path.basename(exe or "")
    a = args or ""
    if base in LLM_EXES or "mlx_lm" in a:
        return "llm"
    if base in IMAGE_EXES or "mlx_engine.py" in a or "ComfyUI" in a or re.search(r"main\.py\b.*--listen", a):
        return "img"
    if (app_dir and re.search(re.escape(app_dir) + r"[/\\][\w./\\-]+\.py\b", a)) or _SVC_ARGS.search(a):
        return "svc"
    return None


def parse_ps(rss_text, args_text):
    """[(pid, ppid, rss bytes, exe, args)] from `ps -axo pid=,ppid=,rss=,comm=` and `ps -axo pid=,args=`."""
    args = {}
    for line in args_text.splitlines():
        parts = line.strip().split(None, 1)
        if parts and parts[0].isdigit():
            args[int(parts[0])] = parts[1] if len(parts) > 1 else ""
    out = []
    for line in rss_text.splitlines():
        parts = line.strip().split(None, 3)
        if len(parts) < 4 or not (parts[0].isdigit() and parts[1].isdigit() and parts[2].isdigit()):
            continue
        pid = int(parts[0])
        out.append((pid, int(parts[1]), int(parts[2]) * 1024, parts[3], args.get(pid, parts[3])))
    return out


def group_processes(procs, app_dir=APP_DIR):
    """Resident bytes and process counts per kind. A process the rules don't place inherits its nearest
    placed ancestor's kind, so a Code agent started by the web UI counts as a Shiel service."""
    kind = {pid: classify_process(exe, args, app_dir) for pid, _pp, _r, exe, args in procs}
    parent = {pid: pp for pid, pp, *_ in procs}

    def resolve(pid):
        seen = 0
        cur = pid
        while cur in kind and seen < 64:
            if kind[cur]:
                return kind[cur]
            cur = parent.get(cur)
            seen += 1
        return None

    out = {k: {"bytes": 0, "count": 0} for k in PROCESS_KINDS}
    for pid, _pp, rss, *_ in procs:
        k = resolve(pid)
        if k:
            out[k]["bytes"] += rss
            out[k]["count"] += 1
    return out


def process_memory():
    """Resident memory of LLM servers, image engines and Shiel's services, or None where `ps` is missing
    (Windows). Resident size counts the model weights a server has mapped and touched, so it can overlap
    what vm_stat calls cached files."""
    if os.name == "nt":
        return None
    rss = _run(["ps", "-axo", "pid=,ppid=,rss=,comm="])
    if not rss.strip():
        return None
    return group_processes(parse_ps(rss, _run(["ps", "-axo", "pid=,args="])))


# ------------------------------------------------------------------ GPU
def parse_ioreg_gpu(text):
    gpus = []
    for block in re.split(r"\n(?=\+-o )", text):
        stats = re.search(r'"PerformanceStatistics" = \{(.*?)\}', block)
        if not stats:
            continue
        s = dict((k, int(v)) for k, v in re.findall(r'"([^"]+)"=(\d+)', stats[1]))
        name = re.search(r'"model" = "([^"]+)"', block)
        cores = re.search(r'"gpu-core-count" = (\d+)', block)
        gpus.append({"name": name[1] if name else "GPU", "cores": int(cores[1]) if cores else None,
                     "util": s.get("Device Utilization %"), "mem_used": s.get("In use system memory"),
                     "mem_alloc": s.get("Alloc system memory"), "mem_total": None})
    return gpus


def parse_nvidia(text):
    gpus = []
    for line in text.strip().splitlines():
        p = [x.strip() for x in line.split(",")]
        if len(p) < 4:
            continue
        try:
            gpus.append({"name": p[0], "util": int(float(p[1])), "mem_used": int(float(p[2])) * 2**20,
                         "mem_total": int(float(p[3])) * 2**20, "cores": None, "mem_alloc": None})
        except ValueError:
            pass
    return gpus


def _drm_gpu_name(dev_dir):
    """Best readable name for a Linux DRM GPU from sysfs (product_name, else vendor/device PCI ID)."""
    try:
        with open(os.path.join(dev_dir, "product_name")) as f:
            name = f.read().strip()
        if name:
            return name
    except OSError:
        pass
    try:
        with open(os.path.join(dev_dir, "vendor")) as f:
            vendor = f.read().strip().lower()
        with open(os.path.join(dev_dir, "device")) as f:
            device = f.read().strip().lower()
        if vendor and device:
            brand = {"0x1002": "AMD GPU", "0x10de": "NVIDIA GPU", "0x8086": "Intel GPU"}.get(vendor)
            return f"{brand} ({device})" if brand else f"GPU ({vendor}:{device})"
    except OSError:
        pass
    return "GPU"


def gpus():
    if hostos.IS_MAC:
        return parse_ioreg_gpu(_run(["ioreg", "-r", "-d", "1", "-w", "0", "-c", "IOAccelerator"]))
    if shutil.which("nvidia-smi"):
        g = parse_nvidia(_run(["nvidia-smi", "--query-gpu=name,utilization.gpu,memory.used,memory.total",
                               "--format=csv,noheader,nounits"]))
        if g:
            return g
    out = []
    base = "/sys/class/drm"
    try:
        cards = sorted(c for c in os.listdir(base) if re.fullmatch(r"card\d+", c))
    except OSError:
        cards = []
    for c in cards:
        d = os.path.join(base, c, "device")
        try:
            with open(os.path.join(d, "gpu_busy_percent")) as f:
                util = int(f.read().strip())
        except (OSError, ValueError):
            continue
        g = {"name": _drm_gpu_name(d), "util": util, "cores": None, "mem_alloc": None, "mem_used": None, "mem_total": None}
        for k, fn in (("mem_used", "mem_info_vram_used"), ("mem_total", "mem_info_vram_total")):
            try:
                with open(os.path.join(d, fn)) as f:
                    g[k] = int(f.read().strip())
            except (OSError, ValueError):
                pass
        out.append(g)
    return out


# ------------------------------------------------------------------ network (cumulative bytes)
def parse_netstat(text):
    """netstat -ibn: one <Link#n> row per interface; byte columns counted from the right."""
    out = {}
    for line in text.splitlines()[1:]:
        p = line.split()
        if len(p) < 7 or not p[2].startswith("<Link#"):
            continue
        try:
            out[p[0].rstrip("*")] = (int(p[-5]), int(p[-2]))
        except ValueError:
            pass
    return out


def parse_proc_net_dev(text):
    out = {}
    for line in text.splitlines()[2:]:
        name, _, rest = line.partition(":")
        p = rest.split()
        if len(p) >= 9:
            out[name.strip()] = (int(p[0]), int(p[8]))
    return out


def net_counters():
    """{interface: (rx bytes, tx bytes)} for real interfaces."""
    if hostos.IS_MAC:
        raw = parse_netstat(_run(["netstat", "-ibn"]))
    else:
        try:
            with open("/proc/net/dev") as f:
                raw = parse_proc_net_dev(f.read())
        except OSError:
            raw = {}
    return {k: v for k, v in raw.items() if not VIRTUAL_IF.match(k)}


# ------------------------------------------------------------------ disk I/O (cumulative bytes)
def parse_ioreg_disk(text):
    r = w = 0
    for m in re.finditer(r'"Statistics" = \{(.*?)\}', text):
        s = dict(re.findall(r'"([^"]+)"=(\d+)', m[1]))
        r += int(s.get("Bytes (Read)", 0))
        w += int(s.get("Bytes (Write)", 0))
    return r, w


def parse_diskstats(text, is_disk=lambda n: True):
    r = w = 0
    for line in text.splitlines():
        p = line.split()
        if len(p) < 10 or not is_disk(p[2]):
            continue
        r += int(p[5]) * 512
        w += int(p[9]) * 512
    return r, w


def disk_io():
    if hostos.IS_MAC:
        return parse_ioreg_disk(_run(["ioreg", "-r", "-c", "IOBlockStorageDriver", "-w", "0"]))

    def whole(n):   # whole disks only: partitions would count twice
        return os.path.exists(f"/sys/block/{n}") and not n.startswith(("loop", "ram", "zram", "dm-"))
    try:
        with open("/proc/diskstats") as f:
            return parse_diskstats(f.read(), whole)
    except OSError:
        return None


# ------------------------------------------------------------------ disk space
_dmg_cache = (0.0, set())


def dmg_mounts():
    """Mountpoints of attached disk images (.dmg), via `hdiutil info`; cached briefly."""
    global _dmg_cache
    import time
    now = time.time()
    if now - _dmg_cache[0] < 15:
        return _dmg_cache[1]
    found = set()
    try:
        import plistlib
        import subprocess
        r = subprocess.run(["hdiutil", "info", "-plist"], capture_output=True, timeout=5)
        for img in plistlib.loads(r.stdout).get("images", []):
            for ent in img.get("system-entities", []):
                mp = ent.get("mount-point")
                if mp:
                    found.add(os.path.realpath(mp))
    except Exception:
        pass
    _dmg_cache = (now, found)
    return found


def mounts():
    """[(mountpoint, label)] of the volumes worth showing."""
    if hostos.IS_MAC:
        out = []
        boot = "Macintosh HD"
        dmgs = dmg_mounts()
        try:
            for n in sorted(os.listdir("/Volumes")):
                p = os.path.join("/Volumes", n)
                if os.path.islink(p) and os.path.realpath(p) == "/":
                    boot = n
                elif os.path.ismount(p) and not n.startswith(".") and os.path.realpath(p) not in dmgs:
                    out.append((p, n))
        except OSError:
            pass
        data = "/System/Volumes/Data" if os.path.ismount("/System/Volumes/Data") else "/"
        return [(data, boot)] + out
    out = []
    try:
        with open("/proc/mounts") as f:
            for line in f:
                parts = line.split()
                if len(parts) < 3:
                    continue
                _, mp, fs = parts[:3]
                mp = mp.replace("\\040", " ")
                if fs in REAL_FS and mp != "/boot" and not mp.startswith(("/boot/", "/snap/", "/var/lib/docker")):
                    out.append((mp, "System" if mp == "/" else os.path.basename(mp) or mp))
    except OSError:
        pass
    return out or [("/", "System")]


def disks(paths=None):
    """Space on each volume; `paths` {role: path} marks which volume holds what (app data, images)."""
    seen, out, devs = set(), [], []
    roles_by_dev = {}
    role_paths = {}
    for role, p in (paths or {}).items():
        try:
            real = os.path.realpath(p)
            dev = os.stat(real).st_dev
            roles_by_dev.setdefault(dev, []).append(role)
            role_paths[role] = real
        except OSError:
            pass
    for mp, label in mounts():
        try:
            st = os.statvfs(mp)
            dev = os.stat(mp).st_dev
        except OSError:
            continue
        total = st.f_blocks * st.f_frsize
        fsid = getattr(st, "f_fsid", 0) if hostos.IS_LINUX else 0
        key = ("fsid", fsid) if fsid else ("dev", dev)
        if not total or key in seen:
            continue
        seen.add(key)
        # network volumes can report more available blocks than total blocks
        free = min(st.f_bavail * st.f_frsize, total)
        out.append({"mount": mp, "label": label, "total": total, "free": free,
                    "used": max(0, total - free), "holds": list(roles_by_dev.get(dev, []))})
        devs.append((dev, os.path.realpath(mp)))
    # If a data path's st_dev didn't match any listed mount (e.g. btrfs subvolume, overlay container),
    # mark the closest parent mount so "holds" is never silently dropped.
    assigned = {r for d in out for r in d["holds"]}
    for role, real in role_paths.items():
        if role in assigned or not out:
            continue
        best = None
        for idx, (_, mp_real) in enumerate(devs):
            if real == mp_real or mp_real == "/" or real.startswith(mp_real.rstrip("/") + "/"):
                if best is None or len(mp_real) > len(devs[best][1]):
                    best = idx
        if best is not None:
            out[best]["holds"].append(role)
    # on macOS every APFS volume of the boot container shares one pool: show it once
    return out


# ------------------------------------------------------------------ host facts
def host_info():
    cpu = platform.processor() or platform.machine()
    if hostos.IS_MAC:
        cpu = _run(["sysctl", "-n", "machdep.cpu.brand_string"]).strip() or cpu
        osname = f"macOS {platform.mac_ver()[0]}"
    else:
        try:
            with open("/proc/cpuinfo") as f:
                m = re.search(r"^model name\s*:\s*(.+)$", f.read(), re.M)
                cpu = m[1].strip() if m else cpu
        except OSError:
            pass
        osname = f"Linux {platform.release()}"
        try:
            with open("/etc/os-release") as f:
                m = re.search(r'^PRETTY_NAME="?([^"\n]+)', f.read(), re.M)
                osname = m[1] if m else osname
        except OSError:
            pass
    return {"name": socket.gethostname().split(".")[0], "os": osname, "cpu": cpu,
            "cores": os.cpu_count(), "arch": platform.machine()}


def boot_time():
    if hostos.IS_MAC:
        m = re.search(r"sec = (\d+)", _run(["sysctl", "-n", "kern.boottime"]))
        return int(m[1]) if m else None
    try:
        with open("/proc/stat") as f:
            m = re.search(r"^btime (\d+)", f.read(), re.M)
            return int(m[1]) if m else None
    except OSError:
        return None


# ------------------------------------------------------------------ the sampler
def _rate(now, prev, dt):
    if now is None or prev is None or dt <= 0:
        return None
    return max(0, (now - prev) / dt)   # counters that went backwards (wrap, interface reset) read as 0


class Monitor:
    def __init__(self, paths=None, clock=time.time):
        self.paths = paths or {}
        self.clock = clock
        self.lock = threading.Lock()
        self._sampling = threading.Lock()   # one reading at a time (the thread, or a page asking)
        self.history = collections.deque()
        self.current = None
        self._prev = None
        self._viewed = 0
        self._thread = None
        self._host = None
        self._boot = None

    def sample(self):
        """One reading; rates are against the previous one."""
        with self._sampling:
            return self._sample()

    def _sample(self):
        t = self.clock()
        cpu = cpu_ticks()
        net = net_counters()
        io = disk_io()
        mem = memory()
        try:
            parts = process_memory()
        except Exception:  # noqa: BLE001  (the breakdown is optional; never lose the reading for it)
            parts = None
        if mem is not None and parts is not None:
            mem = {**mem, "parts": parts}
        gs = gpus()
        prev = self._prev
        self._prev = {"t": t, "cpu": cpu, "net": net, "io": io}
        cur = {"t": t, "memory": mem, "gpus": gs, "cpu": None, "rx": None, "tx": None,
               "read": None, "write": None, "interfaces": []}
        if prev:
            dt = t - prev["t"]
            if cpu and prev["cpu"] and cpu[1] > prev["cpu"][1]:
                cur["cpu"] = round(100 * (cpu[0] - prev["cpu"][0]) / (cpu[1] - prev["cpu"][1]), 1)
            ifs = []
            for name, (rx, tx) in net.items():
                if name in prev["net"]:
                    prx, ptx = prev["net"][name]
                    ifs.append({"name": name, "rx": _rate(rx, prx, dt), "tx": _rate(tx, ptx, dt),
                                "rx_total": rx, "tx_total": tx})
            cur["interfaces"] = sorted(ifs, key=lambda i: -((i["rx"] or 0) + (i["tx"] or 0)))
            if ifs:
                cur["rx"] = sum(i["rx"] or 0 for i in ifs)
                cur["tx"] = sum(i["tx"] or 0 for i in ifs)
            if io and prev["io"]:
                cur["read"], cur["write"] = _rate(io[0], prev["io"][0], dt), _rate(io[1], prev["io"][1], dt)
        gpu = max((g["util"] for g in gs if g.get("util") is not None), default=None)
        with self.lock:
            self.current = cur
            if prev:
                kinds = ((mem or {}).get("parts") or {})
                self.history.append((t, cur["cpu"], gpu, (mem or {}).get("used"), cur["rx"], cur["tx"],
                                     cur["read"], cur["write"],
                                     *((kinds.get(k) or {}).get("bytes") for k in PROCESS_KINDS)))
            while self.history and self.history[0][0] < t - KEEP_S:
                self.history.popleft()
        return cur

    def _loop(self):
        while True:
            try:
                self.sample()
            except Exception:  # noqa: BLE001  (a bad reading must never stop the sampler)
                pass
            fast = self.clock() - self._viewed < VIEW_S
            time.sleep(FAST_S if fast else SLOW_S)

    def start(self):
        with self.lock:
            if self._thread:
                return self
            self._thread = threading.Thread(target=self._loop, name="sysstats", daemon=True)
        self._thread.start()
        return self

    def snapshot(self, window=3600, points=360):
        """What /api/admin/system returns: current figures, disks, and `window` s of history."""
        now = self.clock()
        self._viewed = now
        if self._thread is None:
            self.start()
        with self._sampling:
            # first look (no rates yet), or the sampler is on its slow beat: read now so the page is current
            if not self.history:    # no rates yet: take two readings half a second apart
                if self._prev is None:
                    self._sample()
                time.sleep(0.5)
                self._sample()
            elif now - self.current["t"] > FAST_S * 1.5:
                self._sample()
        if self._host is None:
            self._host = host_info()
            self._boot = boot_time()
        with self.lock:
            cur = dict(self.current or {})
            rows = [r for r in self.history if r[0] >= now - window]
        # thin out to at most `points` by averaging neighbours, so a long window stays a small reply
        if len(rows) > points:
            step = len(rows) / points
            thin = []
            for i in range(points):
                chunk = rows[int(i * step):int((i + 1) * step)] or rows[int(i * step):int(i * step) + 1]
                thin.append(tuple(chunk[-1][0] if j == 0 else _avg([c[j] for c in chunk]) for j in range(len(FIELDS))))
            rows = thin
        try:
            load = os.getloadavg()
        except OSError:
            load = None
        return {"now": now, "host": {**self._host, "boot": self._boot, "load": load},
                "current": cur, "disks": disks(self.paths), "window": window,
                "interval": FAST_S, "fields": FIELDS, "history": rows}


def _avg(xs):
    xs = [x for x in xs if x is not None]
    return sum(xs) / len(xs) if xs else None


_MONITOR = None
_MLOCK = threading.Lock()


def get(paths=None):
    global _MONITOR
    with _MLOCK:
        if _MONITOR is None:
            _MONITOR = Monitor(paths)
        elif paths:
            _MONITOR.paths = paths
        return _MONITOR
