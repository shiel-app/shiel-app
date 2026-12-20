"""Tests for Linux dependency bundling (Node.js, CUDA cudart, ROCm pip libs),
multi-engine bundling (llama.cpp, Strata, Basalt, Radiance), and setup auto-benchmarking
with automatic pruning of losing engines (including AMD ROCm vs Vulkan).
"""
import hashlib
import io
import json
import os
import sys
import tarfile
import tempfile
import threading
import types
import unittest
from http.server import BaseHTTPRequestHandler, HTTPServer
from unittest import mock

TESTS_DIR = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(TESTS_DIR)
for p in (TESTS_DIR, ROOT):
    if p not in sys.path:
        sys.path.insert(0, p)

import hermetic  # noqa: E402,F401  (must be imported before hostos/app modules)

import engine_bench  # noqa: E402
import hostos  # noqa: E402
import hwprobe  # noqa: E402
import lora_gguf  # noqa: E402
import setup_apply  # noqa: E402
import setup_plan  # noqa: E402
import shielctl  # noqa: E402

CATALOG = hwprobe.load_catalog()


def _make_tar_gz(path, files):
    """Create a .tar.gz at `path` from a dict of {relpath: bytes_or_str}."""
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with tarfile.open(path, "w:gz") as tf:
        for rel, content in files.items():
            raw = content.encode("utf-8") if isinstance(content, str) else content
            info = tarfile.TarInfo(name=rel)
            info.size = len(raw)
            info.mode = 0o755 if not rel.endswith((".txt", ".json", ".so", ".so.12")) else 0o644
            tf.addfile(info, io.BytesIO(raw))
    return path


def _probe_linux_blackwell():
    return {
        "name": "NVIDIA RTX 5090, 64 GB RAM", "os": "Ubuntu 24.04", "osKind": "linux", "arch": "x64",
        "host": "rig", "ip": "192.168.1.42", "disk": 1000.0, "accel": "cuda",
        "glibc": [2, 39],
        "gpuInfo": {
            "vendor": "nvidia", "name": "NVIDIA GeForce RTX 5090", "vram_gb": 32.0,
            "driver": "580.95.05", "driver_major": 580, "cuda": "13.0",
            "compute_cap": 12.0, "is_blackwell": True, "supports_cuda13": True,
        },
        "llamaTarget": "linux-cuda13", "llama": {"build": "Linux x64, CUDA 13 (bundled runtime)", "mb": 640},
        "torch": "PyTorch for CUDA 13.0", "svc": "systemd user unit",
        "svcPath": "~/.config/systemd/user/shiel-app.service",
        "pools": [
            {"id": "vram", "label": "GPU memory", "gb": 32.0, "sys": 0.8},
            {"id": "ram", "label": "System RAM", "gb": 64.0, "sys": 6.0},
        ],
        "has": {"docker": True}, "details": {}, "ollamaTags": [], "tailscaleDns": "",
        "defaults": {"model": "qwen4-35b-a3b", "ctx": 64, "parallel": 2, "images": ["wai"], "comfy": "install"},
    }


def _probe_linux_ada():
    p = _probe_linux_blackwell()
    p["name"] = "NVIDIA RTX 4090, 64 GB RAM"
    p["llamaTarget"] = "linux-cuda"
    p["gpuInfo"] = {
        "vendor": "nvidia", "name": "NVIDIA GeForce RTX 4090", "vram_gb": 24.0,
        "driver": "570.12", "driver_major": 570, "cuda": "12.8",
        "compute_cap": 8.9, "is_blackwell": False, "supports_cuda13": False,
    }
    p["pools"][0]["gb"] = 24.0
    return p


def _probe_linux_amd_rdna4(has_rocm=False, has_docker=True):
    return {
        "name": "AMD Radeon AI PRO R9700, 64 GB RAM", "os": "Ubuntu 24.04", "osKind": "linux", "arch": "x64",
        "host": "amdbox", "ip": "192.168.1.43", "disk": 800.0, "accel": "rocm",
        "glibc": [2, 39],
        "gpuInfo": {
            "vendor": "amd", "name": "AMD Radeon AI PRO R9700", "vram_gb": 32.0,
            "gfx_target": "gfx1201", "rocm_version": "7.2" if has_rocm else "",
            "rocm_bundled": False, "kfd_ok": True, "dri_ok": True, "vulkan_ok": True,
        },
        "llamaTarget": "linux-vulkan", "llama": {"build": "Linux x64, Vulkan", "mb": 41},
        "torch": "PyTorch for ROCm 7.2", "svc": "systemd user unit",
        "svcPath": "~/.config/systemd/user/shiel-app.service",
        "pools": [
            {"id": "vram", "label": "GPU memory", "gb": 32.0, "sys": 0.8},
            {"id": "ram", "label": "System RAM", "gb": 64.0, "sys": 6.0},
        ],
        "has": {**({"rocm": True} if has_rocm else {}), **({"docker": True} if has_docker else {})},
        "details": {}, "ollamaTags": [], "tailscaleDns": "",
        "defaults": {"model": "qwen4-35b-a3b", "ctx": 64, "parallel": 2, "images": ["wai"], "comfy": "install"},
    }


class TestLinuxGpuProbes(unittest.TestCase):
    def test_nvidia_compute_cap_and_driver_parsing(self):
        nv = hwprobe.parse_nvidia_smi("NVIDIA GeForce RTX 5090, 32607, 580.95.05, 12.0\n")
        self.assertEqual(len(nv), 1)
        self.assertEqual(nv[0]["driver_major"], 580)
        self.assertEqual(nv[0]["compute_cap"], 12.0)

        # Backward compatibility with 3-column output
        nv3 = hwprobe.parse_nvidia_smi("NVIDIA GeForce RTX 4090, 24564, 570.12\n")
        self.assertEqual(nv3[0]["driver_major"], 570)
        self.assertNotIn("compute_cap", nv3[0])

    def test_amd_gfx_parsers(self):
        self.assertEqual(hwprobe.parse_amd_gfx_target("Name: gfx000\nName: gfx1201\n"), "gfx1201")
        self.assertEqual(hwprobe.parse_amd_gfx_target("ISA: gfx1151"), "gfx1151")
        self.assertEqual(hwprobe.parse_kfd_gfx_version("120001"), "gfx1201")
        self.assertEqual(hwprobe.parse_kfd_gfx_version("110501"), "gfx1151")
        self.assertEqual(hwprobe.parse_kfd_gfx_version("90006"), "gfx906")
        self.assertEqual(hwprobe.parse_kfd_gfx_version("0"), "")

    def test_hostos_bundled_node_and_runtime_libs(self):
        with tempfile.TemporaryDirectory() as td:
            app_dir = os.path.join(td, "shiel-app")
            node_bin = os.path.join(app_dir, "node", "bin")
            nvm_bin = os.path.join(td, ".nvm", "versions", "node", "v20.11.0", "bin")
            cuda_lib = os.path.join(app_dir, "runtimes", "cuda", "lib")
            rocm_site_lib = os.path.join(app_dir, "runtimes", "rocm", "lib", "python3.12", "site-packages", "_rocm_sdk_libraries_gfx1201", "lib")
            for d in (node_bin, nvm_bin, cuda_lib, rocm_site_lib):
                os.makedirs(d, exist_ok=True)

            ndirs = hostos.node_dirs(home=td, app_dir=app_dir)
            self.assertEqual(ndirs[0], node_bin)
            self.assertIn(nvm_bin, ndirs)

            ldirs = hostos.bundled_runtime_lib_dirs(app_dir=app_dir)
            self.assertIn(cuda_lib, ldirs)
            self.assertIn(rocm_site_lib, ldirs)


class TestBundledDependencies(unittest.TestCase):
    def test_resolve_llama_skips_empty_latest_and_finds_cudart(self):
        def fake_fetch(url, catalog=None):
            if url.endswith("/releases/latest"):
                return {"tag_name": "v1.1.1", "assets": []}
            if "/releases?per_page=" in url:
                return [{
                    "tag_name": "b13043",
                    "prerelease": True,
                    "assets": [
                        {"name": "llama-b13043-bin-ubuntu-cuda-13.5-x64.tar.gz",
                         "browser_download_url": "https://github.com/ggml-org/llama.cpp/releases/download/b13043/llama-b13043-bin-ubuntu-cuda-13.5-x64.tar.gz",
                         "size": 640_000_000},
                        {"name": "cudart-llama-b13043-bin-ubuntu-cuda-13.5-x64.tar.gz",
                         "browser_download_url": "https://github.com/ggml-org/llama.cpp/releases/download/b13043/cudart-llama-b13043-bin-ubuntu-cuda-13.5-x64.tar.gz",
                         "size": 310_000_000},
                        {"name": "llama-b13043-bin-ubuntu-rocm-10.0-x64.tar.gz",
                         "browser_download_url": "https://github.com/ggml-org/llama.cpp/releases/download/b13043/llama-b13043-bin-ubuntu-rocm-10.0-x64.tar.gz",
                         "size": 140_000_000},
                        {"name": "llama-b13043-bin-ubuntu-vulkan-x64.tar.gz",
                         "browser_download_url": "https://github.com/ggml-org/llama.cpp/releases/download/b13043/llama-b13043-bin-ubuntu-vulkan-x64.tar.gz",
                         "size": 41_000_000},
                    ],
                }]
            raise RuntimeError("unexpected url " + url)

        rel_cuda = setup_apply.resolve_llama_release("linux-cuda13", CATALOG, fetch_json=fake_fetch)
        self.assertEqual(rel_cuda["tag"], "b13043")
        self.assertIn("cuda-13.5-x64", rel_cuda["name"])
        self.assertIn("cudart", rel_cuda)
        self.assertIn("cudart-llama-b13043", rel_cuda["cudart"]["name"])

        rel_rocm = setup_apply.resolve_llama_release("linux-rocm", CATALOG, fetch_json=fake_fetch)
        self.assertIn("rocm-10.0-x64", rel_rocm["name"])

        rel_vk = setup_apply.resolve_llama_release("linux-vulkan", CATALOG, fetch_json=fake_fetch)
        self.assertIn("vulkan-x64", rel_vk["name"])

    def test_node_install_verifies_sha256_and_code_install_uses_bundled_npm(self):
        with tempfile.TemporaryDirectory() as td:
            paths = setup_apply.default_paths(app_dir=os.path.join(td, "app"), config_dir=os.path.join(td, "cfg"), home=td)
            archive_src = os.path.join(td, "node-bundle.tar.gz")
            _make_tar_gz(archive_src, {
                "node-v22.14.0-linux-x64/bin/node": "#!/bin/sh\necho v22.14.0\n",
                "node-v22.14.0-linux-x64/bin/npm": "#!/bin/sh\nexit 0\n",
            })
            with open(archive_src, "rb") as f:
                digest = hashlib.sha256(f.read()).hexdigest()

            node_rel = setup_apply.resolve_node_release("linux", "x64", CATALOG, fetch_text=lambda u: f"{digest}  {CATALOG['node']['targets']['linux-x64']}\n{digest}  {CATALOG['node']['targets']['linux-x64-gz']}\n")
            self.assertEqual(node_rel["sha256"], digest)

            seen_cmds = []

            def fake_dl(url, dest, expected_sha256=None, token="", on_progress=None, catalog=None):
                self.assertEqual(expected_sha256, digest)
                with open(archive_src, "rb") as s, open(dest, "wb") as d:
                    d.write(s.read())
                return dest

            def fake_run(cmd, **kw):
                seen_cmds.append((cmd, kw.get("env") or {}))
                return types.SimpleNamespace(returncode=0, stdout="", stderr="")

            plan = {
                "actions": [
                    {"id": "node", "kind": "node_install", "what": "Bundle Node.js", "detail": "", "gb": 0.026,
                     "params": {"os_kind": "linux", "arch": "x64"}},
                    {"id": "code", "kind": "code_install", "what": "Install Qwen Code", "detail": "", "gb": 0.25,
                     "params": {"model_id": "qwen4-35b-a3b", "upstream": "http://127.0.0.1:8080"}},
                ],
                "access_url": "http://127.0.0.1:8090",
            }
            job = setup_apply.InstallJob(
                plan, _probe_linux_ada(), CATALOG, paths=paths,
                run_cmd=fake_run, downloader=fake_dl,
                fetch_text=lambda u: f"{digest}  {node_rel['name']}\n",
            )
            with mock.patch("shutil.which", return_value=None):
                job._do_node_install(0, plan["actions"][0]["params"])
                job._do_code_install(1, plan["actions"][1]["params"])

            bundled_node = os.path.join(paths["node_dir"], "bin", "node")
            bundled_npm = os.path.join(paths["node_dir"], "bin", "npm")
            self.assertTrue(os.path.isfile(bundled_node))
            self.assertEqual(seen_cmds[0][0][0], bundled_npm)
            self.assertTrue(seen_cmds[0][1]["PATH"].startswith(os.path.join(paths["node_dir"], "bin")))

    def test_rocm_runtime_and_comfy_bundling_without_system_rocm(self):
        with tempfile.TemporaryDirectory() as td:
            paths = setup_apply.default_paths(app_dir=os.path.join(td, "app"), config_dir=os.path.join(td, "cfg"), home=td)
            # Pre-create ComfyUI folder with requirements.txt containing bare torch to verify filtering
            os.makedirs(paths["comfy_dir"], exist_ok=True)
            with open(os.path.join(paths["comfy_dir"], "requirements.txt"), "w", encoding="utf-8") as f:
                f.write("torch\ntorchvision>=0.19\ntorchaudio\nsafetensors>=0.4\neinops\n")
            vpy = os.path.join(paths["comfy_dir"], "venv", "bin", "python")
            os.makedirs(os.path.dirname(vpy), exist_ok=True)
            open(vpy, "w").close()

            cmds = []
            filtered_reqs = []

            def fake_run(cmd, **kw):
                cmds.append(list(cmd))
                if "-r" in cmd:
                    rfile = cmd[cmd.index("-r") + 1]
                    if os.path.isfile(rfile):
                        with open(rfile, encoding="utf-8") as rf:
                            filtered_reqs.append(rf.read())
                return types.SimpleNamespace(returncode=0, stdout="", stderr="")

            plan = {"actions": [], "access_url": "http://127.0.0.1:8090"}
            job = setup_apply.InstallJob(plan, _probe_linux_amd_rdna4(has_rocm=False), CATALOG, paths=paths, run_cmd=fake_run)
            job.items = [
                {"id": "rt", "kind": "rocm_runtime_install", "what": "", "detail": "", "gb": 0.9, "params": {}, "state": "run", "p": 0.0, "err": "", "tries": 1},
                {"id": "comfy", "kind": "comfy_install", "what": "", "detail": "", "gb": 4.6, "params": {}, "state": "run", "p": 0.0, "err": "", "tries": 1},
            ]
            job._do_rocm_runtime_install(0, {"gfx_target": "gfx1201"})
            job._do_comfy_install(1, {"accel": "rocm", "rocm_found": False, "gfx_target": "gfx1201"})

            flat = [" ".join(c) for c in cmds]
            self.assertTrue(any("rocm[libraries,device-gfx1201]" in s and "repo.amd.com" in s for s in flat), flat)
            self.assertTrue(any("download.pytorch.org/whl/rocm" in s for s in flat), flat)
            self.assertTrue(filtered_reqs)
            self.assertNotIn("torch", filtered_reqs[0])
            self.assertIn("safetensors", filtered_reqs[0])


class TestEngineEligibilityAndPlan(unittest.TestCase):
    def test_eligibility_matrix(self):
        # 1. NVIDIA Blackwell (RTX 5090, CUDA 13) -> llama-cuda13 + Strata + Basalt
        c_bw = engine_bench.eligible_engines(_probe_linux_blackwell(), "qwen4-35b-a3b", CATALOG, choices={"allowExperimental": True})
        self.assertEqual([e["id"] for e in c_bw], ["llama-cuda13", "strata", "basalt"])

        # 2. NVIDIA Ada (RTX 4090, CUDA 12) -> llama-cuda + Strata (no Basalt)
        c_ada = engine_bench.eligible_engines(_probe_linux_ada(), "qwen4-35b-a3b", CATALOG, choices={"allowExperimental": True})
        self.assertEqual([e["id"] for e in c_ada], ["llama-cuda", "strata"])

        # 3. Unsupported model for Strata/Basalt -> llama-cuda13 only
        c_8b = engine_bench.eligible_engines(_probe_linux_blackwell(), "qwen3-8b", CATALOG)
        self.assertEqual([e["id"] for e in c_8b], ["llama-cuda13"])

        # 4. AMD RDNA4 with Docker -> llama-vulkan + llama-rocm + radiance-rocm (and radiance-vulkan when requested)
        with mock.patch("shutil.which", return_value=None):
            c_amd = engine_bench.eligible_engines(_probe_linux_amd_rdna4(has_rocm=False, has_docker=True), "qwen4-35b-a3b", CATALOG)
            self.assertEqual([e["id"] for e in c_amd], ["llama-vulkan", "llama-rocm", "radiance-rocm"])

            c_amd_vk = engine_bench.eligible_engines(
                _probe_linux_amd_rdna4(has_rocm=False, has_docker=True), "qwen4-35b-a3b", CATALOG,
                choices={"radianceVulkan": True},
            )
            # Radiance 2.9.0 has no Vulkan backend: the catalog marks it unavailable, so the choice adds nothing
            self.assertEqual([e["id"] for e in c_amd_vk], ["llama-vulkan", "llama-rocm", "radiance-rocm"])

        # 5. macOS / CPU -> empty (stays on classic llama.cpp path)
        self.assertEqual(engine_bench.eligible_engines({"osKind": "mac", "accel": "mac"}, "qwen4-35b-a3b", CATALOG), [])
        self.assertEqual(engine_bench.eligible_engines({"osKind": "linux", "accel": "cpu"}, "qwen3-8b", CATALOG), [])

    def test_plans_include_bundling_and_autobench(self):
        # Blackwell Express plan
        bw = _probe_linux_blackwell()
        ex_bw = {**setup_plan.express_choices(bw, CATALOG), "autoBench": True, "allowExperimental": True}
        plan_bw = setup_plan.build_plan(bw, ex_bw, CATALOG)
        self.assertTrue(plan_bw["auto_bench"])
        self.assertEqual(plan_bw["engines"], ["llama-cuda13", "strata", "basalt"])
        kinds_bw = [a["kind"] for a in plan_bw["actions"]]
        self.assertIn("engine_benchmark", kinds_bw)
        self.assertEqual(kinds_bw.count("engine_install"), 3)

        # AMD without /opt/rocm + Code mode without Node.js
        amd = _probe_linux_amd_rdna4(has_rocm=False, has_docker=True)
        ch_amd = {**setup_plan.express_choices(amd, CATALOG), "autoBench": True, "code": True, "codeHarness": "qwen", "radianceVulkan": True}
        with mock.patch("shutil.which", return_value=None):
            plan_amd = setup_plan.build_plan(amd, ch_amd, CATALOG)
        kinds_amd = [a["kind"] for a in plan_amd["actions"]]
        self.assertIn("rocm_runtime_install", kinds_amd)
        self.assertIn("engine_benchmark", kinds_amd)
        self.assertIn("node_install", kinds_amd)
        self.assertLess(kinds_amd.index("node_install"), kinds_amd.index("code_install"))
        self.assertEqual(plan_amd["engines"], ["llama-vulkan", "llama-rocm", "radiance-rocm"])
        self.assertEqual(plan_amd["bench_profile"], "code")

        # Explicit single engine skips benchmark
        ch_single = {**ex_bw, "engine": "strata"}
        plan_single = setup_plan.build_plan(bw, ch_single, CATALOG)
        self.assertFalse(plan_single["auto_bench"])
        self.assertEqual(plan_single["engines"], ["strata"])
        self.assertNotIn("engine_benchmark", [a["kind"] for a in plan_single["actions"]])


class TestAutoBenchmarkAndPruning(unittest.TestCase):
    def test_profile_scoring_distinguishes_chat_vs_code(self):
        results = [
            {"id": "radiance-rocm", "name": "Radiance (ROCm)", "backend": "rocm", "ok": True,
             "prefill_tok_s": 3200.0, "decode_tok_s": 88.0, "ttft_ms": 140.0},
            {"id": "llama-vulkan", "name": "llama.cpp (Vulkan)", "backend": "vulkan", "ok": True,
             "prefill_tok_s": 1400.0, "decode_tok_s": 112.0, "ttft_ms": 220.0},
            {"id": "llama-rocm", "name": "llama.cpp (ROCm/HIP)", "backend": "rocm", "ok": False,
             "error": "kernel unsupported"},
        ]
        win_code, _ = engine_bench.score_results(results, profile="code")
        win_chat, _ = engine_bench.score_results(results, profile="chat")
        self.assertEqual(win_code, "radiance-rocm")
        self.assertEqual(win_chat, "llama-vulkan")

    def test_measure_chat_completion_reads_server_timings(self):
        class BenchHandler(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_POST(self):
                n = int(self.headers.get("Content-Length") or 0)
                self.rfile.read(n)
                body = json.dumps({
                    "choices": [{"message": {"content": "Fast response"}}],
                    "usage": {"prompt_tokens": 256, "completion_tokens": 48},
                    "timings": {"prompt_per_second": 2450.5, "predicted_per_second": 118.4, "prompt_ms": 104.5},
                }).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        srv = HTTPServer(("127.0.0.1", 0), BenchHandler)
        t = threading.Thread(target=srv.serve_forever, daemon=True)
        t.start()
        try:
            m = engine_bench._measure_chat_completion(f"http://127.0.0.1:{srv.server_address[1]}", "qwen4-35b-a3b", "hi", 48)
            self.assertEqual(m["prefill_tok_s"], 2450.5)
            self.assertEqual(m["decode_tok_s"], 118.4)
            self.assertEqual(m["ttft_ms"], 104.5)
        finally:
            srv.shutdown()
            srv.server_close()

    def test_end_to_end_nvidia_benchmark_keeps_fastest_and_deletes_losers(self):
        with tempfile.TemporaryDirectory() as td:
            app_dir = os.path.join(td, "app")
            cfg_dir = os.path.join(td, "cfg")
            paths = setup_apply.default_paths(app_dir=app_dir, config_dir=cfg_dir, home=td)
            probe = _probe_linux_blackwell()

            # Build tiny mock release archives for llama-cuda13, cudart, strata, and basalt
            llama_tgz = _make_tar_gz(os.path.join(td, "llama.tar.gz"), {
                "build/bin/llama-server": "#!/bin/sh\nexit 0\n",
                "build/bin/llama-bench": "#!/bin/sh\nexit 0\n",
                "build/bin/libggml.so": b"ELF",
            })
            cudart_tgz = _make_tar_gz(os.path.join(td, "cudart.tar.gz"), {
                "libcudart.so.13": b"CUDA13RT",
                "libcublas.so.13": b"CUBLAS13",
            })
            strata_tgz = _make_tar_gz(os.path.join(td, "strata.tar.gz"), {
                "bin/strata": "#!/bin/sh\nexit 0\n",
            })
            basalt_tgz = _make_tar_gz(os.path.join(td, "basalt.tar.gz"), {
                "basalt-v0.7.1/bin/basalt": "#!/bin/sh\nexit 0\n",
                "basalt-v0.7.1/bin/basalt-bench": "#!/bin/sh\nexit 0\n",
            })
            local_model = os.path.join(td, "Qwen4-35B-A3B-Q5_K_M.gguf")
            with open(local_model, "wb") as f:
                f.write(b"GGUF" + b"\x00" * 64)

            def fake_fetch(url, catalog=None):
                if "ggml-org/llama.cpp" in url:
                    return {
                        "tag_name": "b13043",
                        "assets": [
                            {"name": "llama-b13043-bin-ubuntu-cuda-13.5-x64.tar.gz", "digest": "sha256:" + "a" * 64, "browser_download_url": "https://github.com/llama.tar.gz"},
                            {"name": "cudart-llama-b13043-bin-ubuntu-cuda-13.5-x64.tar.gz", "digest": "sha256:" + "a" * 64, "browser_download_url": "https://github.com/cudart.tar.gz"},
                        ],
                    }
                if "Niko1221/Strata" in url:
                    return {
                        "tag_name": "v0.2.28",
                        "assets": [
                            {"name": "strata-q4-lite-0.1.75.1-linux-x86_64-cuda-cuda13.tar.gz", "digest": "sha256:" + "a" * 64, "browser_download_url": "https://github.com/strata.tar.gz"},
                        ],
                    }
                if "jesdga95/basalt" in url:
                    return {
                        "tag_name": "v0.7.1",
                        "assets": [
                            {"name": "basalt-v0.7.1-linux-x64.tar.gz", "digest": "sha256:" + "a" * 64, "browser_download_url": "https://github.com/basalt.tar.gz"},
                        ],
                    }
                raise RuntimeError("unexpected url: " + url)

            dl_map = {
                "https://github.com/llama.tar.gz": llama_tgz,
                "https://github.com/cudart.tar.gz": cudart_tgz,
                "https://github.com/strata.tar.gz": strata_tgz,
                "https://github.com/basalt.tar.gz": basalt_tgz,
            }

            def fake_dl(url, dest, expected_sha256=None, token="", on_progress=None, catalog=None):
                os.makedirs(os.path.dirname(dest), exist_ok=True)
                with open(dl_map[url], "rb") as s, open(dest, "wb") as d:
                    d.write(s.read())
                return dest

            def fake_bench(eng, stack, pth, profile="balanced", log=None, **kw):
                eid = eng["id"]
                if eid == "strata":
                    return {"id": eid, "name": eng["name"], "family": eng["family"], "backend": eng["backend"],
                            "ok": False, "error": "simulated startup failure"}
                if eid == "basalt":
                    return {"id": eid, "name": eng["name"], "family": eng["family"], "backend": eng["backend"],
                            "ok": True, "prefill_tok_s": 3900.0, "decode_tok_s": 165.0, "ttft_ms": 95.0}
                return {"id": eid, "name": eng["name"], "family": eng["family"], "backend": eng["backend"],
                        "ok": True, "prefill_tok_s": 2400.0, "decode_tok_s": 102.0, "ttft_ms": 140.0}

            choices = {**setup_plan.express_choices(probe, CATALOG), "autoBench": True, "autostart": False, "vision": False,
                       "allowExperimental": True}
            plan = setup_plan.build_plan(probe, choices, CATALOG)
            # Point model step at local fixture and omit install_services/health_check for hermetic run
            actions = []
            for a in plan["actions"]:
                if a["kind"] in ("install_services", "health_check", "engine_model_prep"):
                    continue
                if a["kind"] == "model_download":
                    a = dict(a, params={**a["params"], "local_path": local_model})
                actions.append(a)
            test_plan = {**plan, "actions": actions}

            job = setup_apply.InstallJob(
                test_plan, probe, CATALOG, paths=paths,
                fetch_json=fake_fetch, downloader=fake_dl, bench_fn=fake_bench,
            )
            job._run_from(0)
            snap = job.snapshot()
            self.assertTrue(snap["done"], snap["log"])

            # Basalt won -> basalt dir kept, llama-cuda13 & strata dirs deleted!
            self.assertTrue(os.path.isdir(os.path.join(paths["engines_dir"], "basalt")))
            self.assertFalse(os.path.exists(os.path.join(paths["engines_dir"], "llama-cuda13")))
            self.assertFalse(os.path.exists(os.path.join(paths["engines_dir"], "strata")))
            # Bundled CUDA 13 runtime libs stay in runtimes/cuda/lib for Basalt!
            self.assertTrue(os.path.isfile(os.path.join(paths["runtimes_dir"], "cuda", "lib", "libcudart.so.13")))

            with open(os.path.join(cfg_dir, "stack.json"), encoding="utf-8") as f:
                stack = json.load(f)
            self.assertEqual(stack["engine"]["id"], "basalt")
            self.assertEqual(stack["benchmark"]["winner"], "basalt")
            self.assertEqual(set(stack["benchmark"]["pruned"]), {"llama-cuda13", "strata"})

            spec = setup_apply.engine_server_spec(stack, paths)
            self.assertIn("serve", spec["argv"])
            self.assertTrue(spec["argv"][0].endswith("basalt"))

    def test_amd_rocm_vs_vulkan_prunes_losing_engines_and_unused_rocm_runtime(self):
        with tempfile.TemporaryDirectory() as td:
            paths = setup_apply.default_paths(app_dir=os.path.join(td, "app"), config_dir=os.path.join(td, "cfg"), home=td)
            # Create fake installed engine dirs + bundled ROCm runtime + Radiance docker candidate
            vk_dir = os.path.join(paths["engines_dir"], "llama-vulkan")
            rocm_dir = os.path.join(paths["engines_dir"], "llama-rocm")
            rad_dir = os.path.join(paths["engines_dir"], "radiance-rocm")
            rocm_rt = os.path.join(paths["runtimes_dir"], "rocm")
            for d in (vk_dir, rocm_dir, rad_dir, rocm_rt):
                os.makedirs(d, exist_ok=True)
                with open(os.path.join(d, "payload.bin"), "wb") as f:
                    f.write(b"x" * 4096)

            candidates = [
                {"id": "llama-vulkan", "name": "llama.cpp (Vulkan)", "family": "llama", "backend": "vulkan", "dir": vk_dir, "bin": os.path.join(vk_dir, "llama-server"), "mode": "binary"},
                {"id": "llama-rocm", "name": "llama.cpp (ROCm/HIP)", "family": "llama", "backend": "rocm", "dir": rocm_dir, "bin": os.path.join(rocm_dir, "llama-server"), "mode": "binary"},
                {"id": "radiance-rocm", "name": "Radiance (ROCm)", "family": "radiance", "backend": "rocm", "dir": rad_dir, "bin": "/usr/bin/docker", "docker_image": "stilldeadcode/radiance", "mode": "docker", "pulled_image": True},
            ]
            docker_cmds = []

            def fake_run(cmd, **kw):
                docker_cmds.append(list(cmd))
                return types.SimpleNamespace(returncode=0, stdout="", stderr="")

            prune = engine_bench.prune_losing_engines(
                "llama-vulkan", candidates, paths, keep_rocm_runtime=False, run_cmd=fake_run,
            )
            self.assertEqual(prune["kept"], "llama-vulkan")
            self.assertTrue(os.path.isdir(vk_dir))
            self.assertFalse(os.path.exists(rocm_dir))
            self.assertFalse(os.path.exists(rad_dir))
            self.assertFalse(os.path.exists(rocm_rt))
            self.assertIn(["/usr/bin/docker", "rmi", "stilldeadcode/radiance"], docker_cmds)
            self.assertGreater(prune["freed_bytes"], 0)

    def test_shielctl_bench_updates_stack_and_prunes(self):
        with tempfile.TemporaryDirectory() as td:
            paths = setup_apply.default_paths(app_dir=os.path.join(td, "app"), config_dir=os.path.join(td, "cfg"), home=td)
            os.makedirs(paths["config_dir"], exist_ok=True)
            stack = {
                "backend": "managed", "model_id": "qwen4-35b-a3b", "model_name": "Qwen4 35B",
                "model_path": os.path.join(td, "model.gguf"), "llama_run": {"ctx": 65536, "parallel": 2},
            }
            setup_apply._write_json(os.path.join(paths["config_dir"], "stack.json"), stack)

            def fake_install(eid, probe, cat, pths, **kw):
                d = os.path.join(pths["engines_dir"], eid)
                os.makedirs(d, exist_ok=True)
                return {"id": eid, "name": eid, "family": "radiance" if "radiance" in eid else "llama",
                        "backend": "vulkan" if "vulkan" in eid else "rocm", "dir": d, "bin": os.path.join(d, eid), "mode": "binary"}

            def fake_bench(eng, st, pths, **kw):
                speeds = {
                    "llama-vulkan": (1600.0, 95.0),
                    "llama-rocm": (2100.0, 82.0),
                    "radiance-rocm": (3500.0, 125.0),
                    "radiance-vulkan": (2900.0, 138.0),
                }
                pp, tg = speeds[eng["id"]]
                return {"id": eng["id"], "name": eng["name"], "family": eng["family"], "backend": eng["backend"],
                        "ok": True, "prefill_tok_s": pp, "decode_tok_s": tg, "ttft_ms": 110.0}

            args = types.SimpleNamespace(profile="chat", engines=None, radiance_vulkan=True, keep_all=False)
            lines = []
            with mock.patch("shutil.which", return_value=None), mock.patch.object(shielctl, "cmd_stop", return_value=0):
                rc = shielctl.cmd_bench(
                    paths, stack, args, catalog=CATALOG,
                    probe_fn=lambda: _probe_linux_amd_rdna4(has_rocm=True, has_docker=True),
                    install_fn=fake_install, bench_fn=fake_bench, out=lines.append,
                )
            self.assertEqual(rc, 0, lines)
            saved = setup_apply._read_json(os.path.join(paths["config_dir"], "stack.json"))
            self.assertEqual(saved["engine"]["id"], "radiance-rocm")   # radiance-vulkan is unavailable in 2.9.0
            self.assertTrue(os.path.isdir(os.path.join(paths["engines_dir"], "radiance-rocm")))
            self.assertFalse(os.path.exists(os.path.join(paths["engines_dir"], "radiance-vulkan")))
            self.assertFalse(os.path.exists(os.path.join(paths["engines_dir"], "llama-vulkan")))
            self.assertFalse(os.path.exists(os.path.join(paths["engines_dir"], "llama-rocm")))


class TestEngineOptimalFormatsAndMultiEngineLora(unittest.TestCase):
    def test_single_engine_downloads_optimal_native_format_without_gguf(self):
        bw = _probe_linux_blackwell()
        # Selecting Basalt directly for Qwen4-35B downloads Qwen4-35B-A3B-NVFP4.basalt (and skips GGUF + mmproj!)
        ch_basalt = {**setup_plan.express_choices(bw, CATALOG), "engine": "basalt"}
        plan_b = setup_plan.build_plan(bw, ch_basalt, CATALOG)
        kinds_b = [a["kind"] for a in plan_b["actions"]]
        self.assertNotIn("model_download", kinds_b)
        self.assertNotIn("mmproj_download", kinds_b)
        self.assertIn("engine_model_prep", kinds_b)
        prep_b = next(a for a in plan_b["actions"] if a["kind"] == "engine_model_prep")
        self.assertEqual(prep_b["params"]["model_plan"]["strategy"], "native_download")
        self.assertEqual(prep_b["params"]["model_plan"]["repo"], "jesdga/Qwen4-35B-A3B-Basalt")
        self.assertEqual(prep_b["params"]["model_plan"]["primary"], "Qwen4-35B-A3B-NVFP4.basalt")

        # Selecting Strata picks the VRAM-appropriate tier: Ultra on 32 GB RTX 5090, Balanced on 24 GB RTX 4090
        ch_strata_bw = {**setup_plan.express_choices(bw, CATALOG), "engine": "strata"}
        prep_s_bw = next(a for a in setup_plan.build_plan(bw, ch_strata_bw, CATALOG)["actions"] if a["kind"] == "engine_model_prep")
        self.assertEqual(prep_s_bw["params"]["model_plan"]["pack_id"], "ultra")

        ada = _probe_linux_ada()
        ch_strata_ada = {**setup_plan.express_choices(ada, CATALOG), "engine": "strata"}
        prep_s_ada = next(a for a in setup_plan.build_plan(ada, ch_strata_ada, CATALOG)["actions"] if a["kind"] == "engine_model_prep")
        self.assertEqual(prep_s_ada["params"]["model_plan"]["pack_id"], "balanced")

        # Selecting Radiance on 32 GB VRAM + 64 GB RAM picks IQ8R .rad pack; on tight 32 GB RAM falls back to GGUF->.rad conversion!
        amd_big = _probe_linux_amd_rdna4(has_rocm=True, has_docker=True)
        ch_rad = {**setup_plan.express_choices(amd_big, CATALOG), "engine": "radiance-rocm"}
        prep_r_big = next(a for a in setup_plan.build_plan(amd_big, ch_rad, CATALOG)["actions"] if a["kind"] == "engine_model_prep")
        self.assertEqual(prep_r_big["params"]["model_plan"]["strategy"], "native_download")
        self.assertEqual(prep_r_big["params"]["model_plan"]["primary"], "qwen4-35b-a3b-iq8r-df2.rad")

        amd_tight = _probe_linux_amd_rdna4(has_rocm=True, has_docker=True)
        amd_tight["pools"] = [{"id": "vram", "label": "GPU", "gb": 24.0, "sys": 0.8}, {"id": "ram", "label": "RAM", "gb": 24.0, "sys": 4.0}]
        plan_r_tight = setup_plan.build_plan(amd_tight, ch_rad, CATALOG)
        kinds_rt = [a["kind"] for a in plan_r_tight["actions"]]
        self.assertIn("model_download", kinds_rt)
        prep_rt = next(a for a in plan_r_tight["actions"] if a["kind"] == "engine_model_prep")
        self.assertEqual(prep_rt["params"]["model_plan"]["strategy"], "convert_gguf")

    def test_unfiltered_lora_filters_autobench_to_lora_capable_engines(self):
        bw = _probe_linux_blackwell()
        # With Unfiltered LoRA enabled in auto mode on NVIDIA, Basalt & Strata (no runtime LoRA) are skipped
        c_nv = engine_bench.eligible_engines(bw, "qwen4-35b-a3b", CATALOG, choices={"lora": True, "engine": "auto"})
        self.assertEqual([e["id"] for e in c_nv], ["llama-cuda13"])

        # On AMD with Unfiltered LoRA enabled, llama-vulkan, llama-rocm AND radiance-rocm all support runtime LoRA!
        amd = _probe_linux_amd_rdna4(has_rocm=True, has_docker=True)
        with mock.patch("shutil.which", return_value=None):
            c_amd = engine_bench.eligible_engines(amd, "qwen4-35b-a3b", CATALOG, choices={"lora": True, "engine": "auto"})
        self.assertEqual([e["id"] for e in c_amd], ["llama-vulkan", "llama-rocm", "radiance-rocm"])

    def test_lora_gguf_generic_architecture_and_roundtrip_peft_for_all_engines(self):
        import test_lora_gguf as lg
        with tempfile.TemporaryDirectory() as td:
            # 1. Generic non-qwen4exp model (e.g. qwen3 dense) supports q_proj / gate_proj / down_proj
            st_q3 = os.path.join(td, "q3.safetensors")
            cfg_q3 = os.path.join(td, "q3_cfg.json")
            lg.write_safetensors(st_q3, {
                "base_model.model.model.layers.0.self_attn.q_proj.lora_A.weight": ([2, 8], lg.seq(16, 1.0)),
                "base_model.model.model.layers.0.self_attn.q_proj.lora_B.weight": ([8, 2], lg.seq(16, 20.0)),
                "base_model.model.model.layers.0.mlp.gate_proj.lora_A.weight": ([2, 8], lg.seq(16, 40.0)),
                "base_model.model.model.layers.0.mlp.gate_proj.lora_B.weight": ([8, 2], lg.seq(16, 60.0)),
            })
            with open(cfg_q3, "w") as f:
                json.dump({"r": 2, "lora_alpha": 4}, f)
            gguf_q3 = os.path.join(td, "q3.gguf")
            n = lora_gguf.convert_peft_dir(st_q3, cfg_q3, gguf_q3, {"architecture": "qwen3"})
            self.assertEqual(n, 4)
            kv, tensors, _ = lg.read_gguf(gguf_q3)
            self.assertEqual(kv["general.architecture"], "qwen3")
            self.assertIn("blk.0.attn_q.weight.lora_a", tensors)
            self.assertIn("blk.0.ffn_gate.weight.lora_b", tensors)

            # 2. Reverse conversion: Qwen4 GGUF LoRA -> PEFT -> GGUF round-trip preserves exact tensor values!
            st_q4 = os.path.join(td, "q4.safetensors")
            cfg_q4 = os.path.join(td, "q4_cfg.json")
            orig_tensors = lg.adapter_tensors()
            lg.write_safetensors(st_q4, orig_tensors)
            with open(cfg_q4, "w") as f:
                json.dump({"r": lg.RANK, "lora_alpha": 4}, f)
            gguf_q4 = os.path.join(td, "q4.gguf")
            lora_gguf.convert_peft_dir(st_q4, cfg_q4, gguf_q4, lg.META)

            peft_out = os.path.join(td, "peft_from_gguf")
            cnt, rcfg = lora_gguf.gguf_to_peft(gguf_q4, peft_out, ssm_heads=lg.META["ssm_heads"])
            self.assertEqual(cnt, 8)
            self.assertEqual(rcfg["r"], lg.RANK)
            self.assertEqual(rcfg["lora_alpha"], 4.0)
            gguf_q4_rt = os.path.join(td, "q4_rt.gguf")
            lora_gguf.convert_peft_dir(
                os.path.join(peft_out, "adapter_model.safetensors"),
                os.path.join(peft_out, "adapter_config.json"),
                gguf_q4_rt, lg.META,
            )
            _, t_orig, _ = lg.read_gguf(gguf_q4)
            _, t_rt, _ = lg.read_gguf(gguf_q4_rt)
            for k in t_orig:
                self.assertEqual(t_orig[k][0], t_rt[k][0])
                self.assertEqual(t_orig[k][2], t_rt[k][2], f"mismatch after GGUF->PEFT->GGUF roundtrip for {k}")

            # 3. prepare_adapter_for_engine covers llama, radiance, strata, and basalt cleanly
            out_root = os.path.join(td, "prepared")
            r_llama = lora_gguf.prepare_adapter_for_engine(st_q4, out_root, "llama", config_path=cfg_q4, meta=lg.META)
            self.assertEqual(r_llama["format"], "gguf")
            self.assertTrue(r_llama["runtime_toggle"])
            self.assertTrue(os.path.isfile(r_llama["path"]))

            r_rad = lora_gguf.prepare_adapter_for_engine(gguf_q4, out_root, "radiance", meta=lg.META)
            self.assertEqual(r_rad["format"], "peft")
            self.assertEqual(r_rad["protocol"], "radiance")
            self.assertTrue(r_rad["runtime_toggle"])
            self.assertTrue(r_rad["needs_lora_plain"])
            self.assertTrue(os.path.isfile(os.path.join(r_rad["path"], "adapter_model.safetensors")))

            r_strata = lora_gguf.prepare_adapter_for_engine(st_q4, out_root, "strata", config_path=cfg_q4, meta=lg.META)
            self.assertFalse(r_strata["runtime_toggle"])
            self.assertTrue(r_strata["note"])

            r_basalt = lora_gguf.prepare_adapter_for_engine(st_q4, out_root, "basalt", config_path=cfg_q4, meta=lg.META)
            self.assertFalse(r_basalt["runtime_toggle"])
            self.assertTrue(r_basalt["note"])

    def test_pruning_deletes_losing_native_model_packs_and_unused_benchmark_gguf(self):
        with tempfile.TemporaryDirectory() as td:
            paths = setup_apply.default_paths(app_dir=os.path.join(td, "app"), config_dir=os.path.join(td, "cfg"), home=td)
            e_llama = os.path.join(paths["engines_dir"], "llama-cuda13")
            e_basalt = os.path.join(paths["engines_dir"], "basalt")
            e_strata = os.path.join(paths["engines_dir"], "strata")
            m_basalt = os.path.join(paths["models_dir"], "qwen4-35b-a3b", "basalt")
            m_strata = os.path.join(paths["models_dir"], "qwen4-35b-a3b", "strata")
            for d in (e_llama, e_basalt, e_strata, m_basalt, m_strata):
                os.makedirs(d, exist_ok=True)
            gguf_tmp = os.path.join(paths["models_dir"], "qwen4-35b-a3b", "model.gguf")
            basalt_pack = os.path.join(m_basalt, "Qwen4-35B-A3B-NVFP4.basalt")
            strata_pack = os.path.join(m_strata, "Qwen4-35B-A3B-Ultra.strata")
            for fp in (gguf_tmp, basalt_pack, strata_pack):
                with open(fp, "wb") as f:
                    f.write(b"x" * 8192)

            candidates = [
                {"id": "llama-cuda13", "name": "llama", "family": "llama", "backend": "cuda", "dir": e_llama, "model_path": gguf_tmp, "model_dir": os.path.dirname(gguf_tmp)},
                {"id": "basalt", "name": "Basalt", "family": "basalt", "backend": "cuda", "dir": e_basalt, "model_path": basalt_pack, "model_dir": m_basalt, "model_strategy": "native_download"},
                {"id": "strata", "name": "Strata", "family": "strata", "backend": "cuda", "dir": e_strata, "model_path": strata_pack, "model_dir": m_strata, "model_strategy": "native_download"},
            ]
            prune = engine_bench.prune_losing_engines("basalt", candidates, paths, unused_gguf_paths=[gguf_tmp])
            self.assertEqual(prune["kept"], "basalt")
            self.assertTrue(os.path.isfile(basalt_pack))
            self.assertFalse(os.path.exists(m_strata))
            self.assertFalse(os.path.exists(gguf_tmp))
            self.assertFalse(os.path.exists(e_llama))
            self.assertFalse(os.path.exists(e_strata))


if __name__ == "__main__":
    unittest.main()
