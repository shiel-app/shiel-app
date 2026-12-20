"""hwprobe: concurrent probing (same output as a sequential run, and really parallel), the Docker
socket fast path, and the local GGUF cache scan (Ollama, LM Studio, Hugging Face).

Standard library only (unittest), like the rest of the suite."""
import hashlib
import json
import os
import shutil
import socket
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

import hwprobe  # noqa: E402

GGUF_KEYS = {"path", "name", "file", "sizeBytes", "source", "repo", "quant", "isMmproj"}

_ENV_CLEAR = ("OLLAMA_MODELS", "HF_HOME", "HF_HUB_CACHE", "XDG_CACHE_HOME",
              "DOCKER_HOST", "DOCKER_CONTEXT", "DOCKER_CONFIG")

_WHICH = {
    "node": "/fake/bin/node",
    "claude": "/fake/bin/claude",
    "docker": "/fake/bin/docker",
    "tailscale": "/fake/bin/tailscale",
    "llama-server": "/fake/bin/llama-server",
    "draw-things-cli": "/fake/bin/draw-things-cli",
    "swift": "/fake/bin/swift",
}


def _fake_run_output(args):
    name = os.path.basename(args[0])
    if name == "sysctl":
        return 0, "Apple M1 Max\n68719476736", ""
    if name == "ioreg":
        return 0, '+-o AGXAccelerator\n  "model" = "Apple M1 Max"\n  "gpu-core-count" = 32\n', ""
    if name == "node":
        return 0, "v22.12.0", ""
    if name == "claude":
        return 0, "2.1.319 (Claude Code)", ""
    if name == "tailscale":
        return 0, json.dumps({"BackendState": "Running", "Self": {"DNSName": "box.tail.ts.net."}}), ""
    if name == "docker":
        return 0, "27.0.1", ""
    if name == "draw-things-cli":
        return 0, "draw-things-cli 1.2.3", ""
    if name == "xcode-select":
        return 0, "/Applications/Xcode.app/Contents/Developer", ""
    return -1, "", ""


def _fake_http_output(url):
    if ":11434/" in url:
        return {"models": [{"name": "qwen3:8b", "size": 5 * 1024 ** 3}]}
    if ":8080/" in url:
        return {"status": "ok"}
    if ":8188/" in url:
        return {"system": {}}
    return None


class _HomeCase(unittest.TestCase):
    """A temporary HOME with the model-cache / docker env vars cleared."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="hwprobe-"))
        self.home = self.tmp / "home"
        self.home.mkdir()
        env = {k: v for k, v in os.environ.items() if k not in _ENV_CLEAR}
        env["HOME"] = str(self.home)
        env["USERPROFILE"] = str(self.home)
        p = mock.patch.dict(os.environ, env, clear=True)
        p.start()
        self.addCleanup(p.stop)
        self.addCleanup(shutil.rmtree, self.tmp, True)


class _FakeToolsCase(_HomeCase):
    """Deterministic _run/_http_json/_which; set self.delay to add latency to each call."""

    def setUp(self):
        super().setUp()
        self.delay = 0.0
        self.calls = []
        self.lock = threading.Lock()

        def run(args, timeout=3):
            with self.lock:
                self.calls.append(tuple(args))
            if self.delay:
                time.sleep(self.delay)
            return _fake_run_output(args)

        def http_json(url, headers=None, timeout=1.5):
            assert timeout <= 0.3, "loopback probes must use the short timeout"
            if self.delay:
                time.sleep(self.delay)
            return _fake_http_output(url)

        for name, fn in [
            ("_run", run),
            ("_http_json", http_json),
            ("_which", lambda name, extra_dirs=None: _WHICH.get(name)),
            ("_disk_free", lambda path=None: (512.0, "Macintosh HD")),
            ("_lan_ip", lambda: "192.168.1.20"),
            ("_docker_socket_version", lambda timeout=2.0: None),  # undecided -> use the CLI
            # the real one runs `omlx --version` on a Mac that has oMLX: slow and machine-dependent
            ("scan_omlx", lambda catalog=None, os_kind="", arch="": {
                "found": False, "ok": False, "path": "", "version": "", "source": "", "reason": ""}),
        ]:
            p = mock.patch.object(hwprobe, name, fn)
            p.start()
            self.addCleanup(p.stop)


# ------------------------------------------------------------------ parallel == sequential

class ParallelMatchesSequentialTests(_FakeToolsCase):
    def test_probe_machine(self):
        seq = hwprobe.probe_machine(_sequential=True)
        par = hwprobe.probe_machine()
        # Same keys, same order, same values all the way down (dict insertion order included).
        self.assertEqual(json.dumps(par), json.dumps(seq))
        self.assertEqual(list(par), list(seq))
        self.assertEqual(par["localGguf"], [])

    def test_probe_tools_all_accels(self):
        for accel, os_kind in [("mac", "mac"), ("cuda", "linux"), ("rocm", "linux"), ("cpu", "windows")]:
            with self.subTest(accel=accel):
                seq = hwprobe.probe_tools(accel=accel, os_kind=os_kind, _sequential=True)
                par = hwprobe.probe_tools(accel=accel, os_kind=os_kind)
                self.assertEqual(json.dumps(par), json.dumps(seq))

    def test_found_and_details_order(self):
        has, details, found = hwprobe.probe_tools(accel="mac", os_kind="mac")
        self.assertEqual([f.get("k") for f in found],
                         ["ollama", "llama", "comfy", "drawthings", "node", "claude", "tailscale", "docker"])
        self.assertEqual(list(details), ["ollama_tags", "llama_bin", "comfy_url", "drawthings_bin",
                                         "drawthings_version", "node_version", "claude_bin", "claude_version",
                                         "tailscale", "docker_version"])
        self.assertEqual(list(has), ["ollama", "llama", "comfy", "drawthings", "xcode", "node", "claude", "tailscale", "docker"])
        self.assertEqual(details["drawthings_version"], "1.2.3")

        _, _, found = hwprobe.probe_tools(accel="cpu", os_kind="linux")
        self.assertEqual(found[0]["t"], "No GPU for models")
        self.assertNotIn("drawthings", [f.get("k") for f in found])

        _, _, found = hwprobe.probe_tools(accel="rocm", os_kind="linux", rocm_found=True, rocm_version="6.2")
        self.assertEqual([f.get("k") for f in found],
                         ["ollama", "llama", "comfy", "rocm", "node", "claude", "tailscale", "docker"])


# ------------------------------------------------------------------ actually concurrent

class ConcurrencyTests(_FakeToolsCase):
    def test_probe_tools_runs_concurrently(self):
        # 6 probes (3 loopback pings + node, tailscale, docker) x 100 ms: 600 ms if sequential.
        self.delay = 0.1
        t = time.perf_counter()
        par = hwprobe.probe_tools(accel="cuda", os_kind="linux")
        elapsed = time.perf_counter() - t
        self.assertLess(elapsed, 0.3, f"probe_tools took {elapsed:.3f}s; probes are not concurrent")

        t = time.perf_counter()
        seq = hwprobe.probe_tools(accel="cuda", os_kind="linux", _sequential=True)
        self.assertGreaterEqual(time.perf_counter() - t, 0.55)
        self.assertEqual(json.dumps(par), json.dumps(seq))

    def test_probe_machine_runs_concurrently(self):
        self.delay = 0.1
        t = time.perf_counter()
        hwprobe.probe_machine()
        elapsed = time.perf_counter() - t
        # Sequentially this is 7-11 delayed calls depending on the OS (0.7-1.1 s).
        self.assertLess(elapsed, 0.45, f"probe_machine took {elapsed:.3f}s")


# ------------------------------------------------------------------ docker socket fast path

class DockerSocketTests(_HomeCase):
    def test_unix_socket_resolution(self):
        if sys.platform == "win32":
            self.assertIsNone(hwprobe._docker_unix_socket())
            return
        self.assertEqual(hwprobe._docker_unix_socket(), "/var/run/docker.sock")
        with mock.patch.dict(os.environ, {"DOCKER_HOST": "unix:///tmp/custom.sock"}):
            self.assertEqual(hwprobe._docker_unix_socket(), "/tmp/custom.sock")
        with mock.patch.dict(os.environ, {"DOCKER_HOST": "tcp://10.0.0.2:2375"}):
            self.assertIsNone(hwprobe._docker_unix_socket())

        cfg = self.home / ".docker"
        meta = cfg / "contexts" / "meta" / hashlib.sha256(b"colima").hexdigest()
        meta.mkdir(parents=True)
        (meta / "meta.json").write_text(json.dumps(
            {"Name": "colima", "Endpoints": {"docker": {"Host": "unix:///Users/x/.colima/docker.sock"}}}))
        (cfg / "config.json").write_text(json.dumps({"currentContext": "colima"}))
        self.assertEqual(hwprobe._docker_unix_socket(), "/Users/x/.colima/docker.sock")

        (cfg / "config.json").write_text(json.dumps({"currentContext": "remote"}))  # no meta: undecided
        self.assertIsNone(hwprobe._docker_unix_socket())
        with mock.patch.dict(os.environ, {"DOCKER_CONTEXT": "default"}):
            self.assertEqual(hwprobe._docker_unix_socket(), "/var/run/docker.sock")

    @unittest.skipIf(not hasattr(socket, "AF_UNIX") or sys.platform == "win32", "unix sockets")
    def test_socket_version_speaks_http(self):
        d = tempfile.mkdtemp(dir="/tmp" if os.path.isdir("/tmp") else None)  # short: sun_path limit
        self.addCleanup(shutil.rmtree, d, True)
        path = os.path.join(d, "d.sock")
        srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.addCleanup(srv.close)
        srv.bind(path)
        srv.listen(1)

        def serve():
            conn, _ = srv.accept()
            conn.recv(4096)
            body = json.dumps({"Version": "27.3.1", "ApiVersion": "1.47"}).encode()
            conn.sendall(b"HTTP/1.0 200 OK\r\nContent-Type: application/json\r\n\r\n" + body)
            conn.close()

        th = threading.Thread(target=serve, daemon=True)
        th.start()
        with mock.patch.object(hwprobe, "_docker_unix_socket", lambda: path):
            self.assertEqual(hwprobe._docker_socket_version(), "27.3.1")
        th.join(2)
        with mock.patch.object(hwprobe, "_docker_unix_socket", lambda: os.path.join(d, "missing.sock")):
            self.assertEqual(hwprobe._docker_socket_version(), "")
        with mock.patch.object(hwprobe, "_docker_unix_socket", lambda: None):
            self.assertIsNone(hwprobe._docker_socket_version())


class DockerToolTests(_FakeToolsCase):
    def test_socket_version_skips_cli(self):
        with mock.patch.object(hwprobe, "_docker_socket_version", lambda timeout=2.0: "27.3.1"):
            has, details, _ = hwprobe._tool_docker()
        self.assertEqual((has, details), ({"docker": True}, {"docker_version": "27.3.1"}))
        self.assertFalse(any(c[0].endswith("docker") for c in self.calls))
        with mock.patch.object(hwprobe, "_docker_socket_version", lambda timeout=2.0: ""):
            has, _, found = hwprobe._tool_docker()
        self.assertEqual(has, {})
        self.assertEqual(found[0]["t"], "No Docker")
        # Undecided -> falls back to `docker info`.
        has, details, _ = hwprobe._tool_docker()
        self.assertEqual(details, {"docker_version": "27.0.1"})


# ------------------------------------------------------------------ local GGUF scan

def _write(path, data=b"GGUF" + b"\0" * 60):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    return path


def _symlink_ok(tmp):
    try:
        os.symlink(tmp / "nowhere", tmp / "probe-link")
        os.unlink(tmp / "probe-link")
        return True
    except (OSError, NotImplementedError):
        return False


def _ollama_manifest(model_digest, config_digest=None, projector_digest=None):
    layers = [{"mediaType": "application/vnd.ollama.image.model", "digest": model_digest, "size": 64},
              {"mediaType": "application/vnd.ollama.image.template", "digest": "sha256:" + "e" * 64, "size": 10}]
    if projector_digest:
        layers.append({"mediaType": "application/vnd.ollama.image.projector", "digest": projector_digest, "size": 64})
    m = {"schemaVersion": 2, "layers": layers}
    if config_digest:
        m["config"] = {"mediaType": "application/vnd.docker.container.image.v1+json", "digest": config_digest}
    return json.dumps(m).encode()


def _build_tree(home, symlinks=True):
    # Ollama: manifests/<registry>/<namespace>/<model>/<tag> -> blobs/sha256-<hex>
    o = home / ".ollama" / "models"
    a, b, c, p, v, h, missing = ("a" * 64, "b" * 64, "c" * 64, "d" * 64, "7" * 64, "8" * 64, "f" * 64)
    _write(o / "blobs" / f"sha256-{a}", b"GGUF" + b"\0" * 1000)
    _write(o / "blobs" / f"sha256-{b}", json.dumps({"file_type": "Q4_K_M", "model_format": "gguf"}).encode())
    _write(o / "blobs" / f"sha256-{c}", b"GGUF" + b"\0" * 2000)
    _write(o / "blobs" / f"sha256-{p}", b"GGUF" + b"\0" * 300)
    _write(o / "blobs" / f"sha256-{v}", b"GGUF" + b"\0" * 700)
    _write(o / "blobs" / f"sha256-{h}", b"GGUF" + b"\0" * 800)
    man = o / "manifests" / "registry.ollama.ai" / "library"
    _write(man / "qwen3" / "latest", _ollama_manifest(f"sha256:{a}", f"sha256:{b}"))
    _write(man / "qwen3" / "8b-q8_0", _ollama_manifest(f"sha256:{c}"))
    _write(man / "qwen3" / "zz-alias", _ollama_manifest(f"sha256:{a}"))  # same blob as qwen3:latest
    _write(man / "llava" / "7b", _ollama_manifest(f"sha256:{v}", projector_digest=f"sha256:{p}"))
    _write(man / "gone" / "latest", _ollama_manifest(f"sha256:{missing}"))  # blob not on disk
    _write(man / "broken" / "latest", b"{not json")
    _write(o / "manifests" / "hf.co" / "unsloth" / "Qwen3-8B-GGUF" / "Q4_K_M", _ollama_manifest(f"sha256:{h}"))

    # LM Studio, both roots: <publisher>/<repo>/<file>.gguf
    lm = home / ".lmstudio" / "models"
    _write(lm / "lmstudio-community" / "Qwen3-8B-GGUF" / "Qwen3-8B-Q4_K_M.gguf", b"GGUF" + b"\0" * 500)
    _write(lm / "lmstudio-community" / "Qwen3-8B-GGUF" / "README.md", b"hi")
    _write(lm / "loose.gguf")  # not publisher/repo/file: ignored
    _write(home / ".cache" / "lm-studio" / "models" / "bartowski" / "gemma-3-4b-it-GGUF" /
           "mmproj-gemma-3-4b-it-f16.gguf", b"GGUF" + b"\0" * 100)

    # Hugging Face cache: snapshots/<rev>/... are symlinks into blobs/
    repo = home / ".cache" / "huggingface" / "hub" / "models--unsloth--Qwen3-4B-GGUF"
    blob = _write(repo / "blobs" / ("9" * 64), b"GGUF" + b"\0" * 4096)
    snap = repo / "snapshots" / "abc123"
    snap.mkdir(parents=True)
    if symlinks:
        os.symlink(blob, snap / "Qwen3-4B-IQ4_XS.gguf")
        os.symlink(repo / "blobs" / "incomplete", snap / "Qwen3-4B-Q8_0.gguf")  # dangling: skipped
    else:
        _write(snap / "Qwen3-4B-IQ4_XS.gguf", b"GGUF" + b"\0" * 4096)
    _write(snap / "sub" / "mmproj-F16.gguf", b"GGUF" + b"\0" * 10)
    _write(snap / "config.json", b"{}")
    (home / ".cache" / "huggingface" / "hub" / "CACHEDIR.TAG").write_text("x")
    return o


class QuantParseTests(unittest.TestCase):
    def test_parse_gguf_quant(self):
        cases = [
            ("Qwen3-8B-Q4_K_M.gguf", "Q4_K_M"),
            ("qwen3-8b-q4_K_M", "Q4_K_M"),
            ("Qwen3-30B-A3B-UD-Q4_K_XL.gguf", "Q4_K_XL"),
            ("model.IQ4_XS.gguf", "IQ4_XS"),
            ("gemma-3-4b-it-Q8_0.gguf", "Q8_0"),
            ("Qwen3-8B-BF16.gguf", "BF16"),
            ("mmproj-F16.gguf", "F16"),
            ("llama-fp16.gguf", "F16"),
            ("m-Q6_K.gguf", "Q6_K"),
            ("latest", ""),
            ("8b", ""),
            ("", ""),
            (None, ""),
        ]
        for name, quant in cases:
            with self.subTest(name=name):
                self.assertEqual(hwprobe.parse_gguf_quant(name), quant)


class LocalGgufScanTests(_HomeCase):
    def test_all_layouts(self):
        symlinks = _symlink_ok(self.tmp)
        o = _build_tree(self.home, symlinks=symlinks)
        t = time.perf_counter()
        res = hwprobe.scan_local_gguf()
        self.assertLess(time.perf_counter() - t, 0.5)

        for r in res:
            self.assertEqual(set(r), GGUF_KEYS)
            self.assertTrue(os.path.isabs(r["path"]))
            self.assertEqual(r["path"], os.path.realpath(r["path"]))
            self.assertIsInstance(r["sizeBytes"], int)
            self.assertIsInstance(r["isMmproj"], bool)
        self.assertEqual([r["source"] for r in res], sorted(r["source"] for r in res))
        self.assertEqual(res, sorted(res, key=lambda r: (r["source"], r["name"].lower())))

        by_name = {(r["source"], r["name"]): r for r in res if not r["isMmproj"]}
        ol = by_name[("ollama", "qwen3:latest")]
        self.assertEqual(ol["file"], "qwen3-latest.gguf")
        self.assertEqual(ol["quant"], "Q4_K_M")  # from the config blob's file_type
        self.assertEqual(ol["path"], os.path.realpath(o / "blobs" / ("sha256-" + "a" * 64)))
        self.assertEqual((ol["sizeBytes"], ol["repo"]), (1004, ""))
        self.assertEqual(by_name[("ollama", "qwen3:8b-q8_0")]["quant"], "Q8_0")
        # zz-alias shares qwen3:latest's blob: listed once.
        self.assertNotIn(("ollama", "qwen3:zz-alias"), by_name)
        self.assertEqual(sum(1 for r in res if r["path"] == ol["path"]), 1)
        self.assertNotIn(("ollama", "gone:latest"), by_name)
        self.assertNotIn(("ollama", "broken:latest"), by_name)
        llava = [r for r in res if r["name"] == "llava:7b"]
        self.assertEqual(sorted(r["isMmproj"] for r in llava), [False, True])
        proj = next(r for r in llava if r["isMmproj"])
        self.assertEqual((proj["file"], proj["quant"], proj["sizeBytes"]), ("llava-7b-mmproj.gguf", "", 304))
        hfo = by_name[("ollama", "hf.co/unsloth/Qwen3-8B-GGUF:Q4_K_M")]
        self.assertEqual((hfo["repo"], hfo["quant"], hfo["file"]),
                         ("unsloth/Qwen3-8B-GGUF", "Q4_K_M", "Qwen3-8B-GGUF-Q4_K_M.gguf"))

        lm = by_name[("lmstudio", "Qwen3-8B-Q4_K_M")]
        self.assertEqual((lm["repo"], lm["quant"], lm["file"], lm["sizeBytes"]),
                         ("lmstudio-community/Qwen3-8B-GGUF", "Q4_K_M", "Qwen3-8B-Q4_K_M.gguf", 504))
        mm = next(r for r in res if r["name"] == "mmproj-gemma-3-4b-it-f16")
        self.assertEqual((mm["source"], mm["isMmproj"], mm["quant"], mm["repo"]),
                         ("lmstudio", True, "F16", "bartowski/gemma-3-4b-it-GGUF"))
        self.assertFalse(any(r["file"] == "loose.gguf" for r in res))

        hf = by_name[("hf", "Qwen3-4B-IQ4_XS")]
        self.assertEqual((hf["repo"], hf["quant"], hf["file"]), ("unsloth/Qwen3-4B-GGUF", "IQ4_XS", "Qwen3-4B-IQ4_XS.gguf"))
        self.assertEqual(hf["sizeBytes"], 4100)  # the blob's real size, not the symlink's
        if symlinks:
            self.assertTrue(hf["path"].endswith("9" * 64))
        self.assertNotIn(("hf", "Qwen3-4B-Q8_0"), by_name)  # dangling symlink
        self.assertTrue(next(r for r in res if r["name"] == "mmproj-F16")["isMmproj"])
        self.assertEqual(len(res), 9)

    def test_env_overrides(self):
        models = self.tmp / "elsewhere" / "ollama"
        a = "a" * 64
        _write(models / "blobs" / f"sha256-{a}")
        _write(models / "manifests" / "registry.ollama.ai" / "acme" / "tiny" / "q4_0", _ollama_manifest(f"sha256:{a}"))
        hf_home = self.tmp / "hfhome"
        _write(hf_home / "hub" / "models--org--repo" / "snapshots" / "r1" / "x-Q5_K_S.gguf")
        with mock.patch.dict(os.environ, {"OLLAMA_MODELS": str(models), "HF_HOME": str(hf_home)}):
            res = hwprobe.scan_local_gguf()
        self.assertEqual([(r["source"], r["name"], r["quant"]) for r in res],
                         [("hf", "x-Q5_K_S", "Q5_K_S"), ("ollama", "acme/tiny:q4_0", "Q4_0")])
        self.assertEqual(res[0]["repo"], "org/repo")

    def test_ollama_blob_without_gguf_magic_skipped(self):
        o = self.home / ".ollama" / "models"
        a = "a" * 64
        _write(o / "blobs" / f"sha256-{a}", b"ggml" + b"\0" * 10)
        _write(o / "manifests" / "registry.ollama.ai" / "library" / "old" / "latest", _ollama_manifest(f"sha256:{a}"))
        self.assertEqual(hwprobe.scan_local_gguf(), [])

    def test_bounded_and_never_throws(self):
        for i in range(30):
            _write(self.home / ".lmstudio" / "models" / "pub" / f"repo{i}" / f"m{i}-Q4_0.gguf")
        self.assertEqual(len(hwprobe.scan_local_gguf(max_files=5)), 5)
        self.assertLess(len(hwprobe.scan_local_gguf(max_entries=10)), 30)

        def boom(*a, **k):
            raise RuntimeError("unexpected")

        (self.home / ".ollama" / "models").mkdir(parents=True)
        with mock.patch.object(hwprobe, "_scan_ollama", boom):
            self.assertEqual(len(hwprobe.scan_local_gguf()), 30)  # other caches still reported
        with mock.patch.object(hwprobe, "_gguf_roots", boom):
            self.assertEqual(hwprobe.scan_local_gguf(), [])

    def test_empty_home(self):
        self.assertEqual(hwprobe.scan_local_gguf(), [])


class ProbeMachineGgufTests(_FakeToolsCase):
    def test_probe_exposes_local_gguf(self):
        _write(self.home / ".lmstudio" / "models" / "p" / "r" / "m-Q6_K.gguf")
        probe = hwprobe.probe_machine()
        self.assertEqual([r["file"] for r in probe["localGguf"]], ["m-Q6_K.gguf"])
        self.assertEqual(set(probe["localGguf"][0]), GGUF_KEYS)
        self.assertEqual(probe["localGguf"][0]["quant"], "Q6_K")


if __name__ == "__main__":
    unittest.main()
