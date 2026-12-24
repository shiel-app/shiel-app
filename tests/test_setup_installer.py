"""Unit and integration tests for Shiel's one-click installer & setup wizard.

Covers hwprobe.py, setup_plan.py, setup_apply.py, setup_server.py, and shielctl.py.
Standard library only — runs hermetically with temporary directories and local mock HTTP servers.
"""
import hashlib
import http.client
import json
import os
import plistlib
import subprocess
import sys
import tarfile
import tempfile
import threading
import time
import unittest
import urllib.request
import zipfile
from http.server import BaseHTTPRequestHandler, HTTPServer

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(ROOT, "tests"))

import hermetic  # noqa: E402,F401  (first: a scratch config dir, never ~/.config/shiel)
import hwprobe  # noqa: E402
import setup_apply  # noqa: E402
import setup_plan  # noqa: E402
import setup_server  # noqa: E402

CATALOG = hwprobe.load_catalog()


def _probe_mac_64():
    return {
        "name": "Apple M1 Max, 64 GB", "os": "macOS 26.1", "osKind": "mac", "arch": "arm64",
        "host": "macbook", "ip": "192.168.1.20", "disk": 400.0, "accel": "mac",
        "llamaTarget": "mac-arm64", "llama": {"build": "macOS arm64, Metal", "mb": 34},
        "torch": "PyTorch for Apple Silicon (MPS)", "svc": "launchd agent",
        "svcPath": "~/Library/LaunchAgents/local.shiel.app.plist",
        "pools": [{"id": "main", "label": "Unified memory", "gb": 64.0, "sys": 8.0}],
        "has": {"ollama": True, "node": True, "tailscale": True},
        "details": {"drawthings_bin": ""}, "ollamaTags": [{"tag": "qwen3:30b-a3b", "gb": 18.6}],
        "tailscaleDns": "macbook.tailnet.ts.net",
        "defaults": {"model": "qwen4-35b-a3b", "ctx": 128, "parallel": 2, "images": ["wai", "flux2"], "comfy": "install"},
    }


def _probe_rtx_4090():
    return {
        "name": "NVIDIA RTX 4090, 64 GB RAM", "os": "Ubuntu 24.04", "osKind": "linux", "arch": "x64",
        "host": "desktop", "ip": "192.168.1.40", "disk": 1000.0, "accel": "cuda",
        "llamaTarget": "linux-cuda", "llama": {"build": "Linux x64, CUDA 12", "mb": 612},
        "torch": "PyTorch for CUDA 12.4", "svc": "systemd user unit",
        "svcPath": "~/.config/systemd/user/shiel-app.service",
        "pools": [
            {"id": "vram", "label": "GPU memory", "gb": 24.0, "sys": 0.8},
            {"id": "ram", "label": "System RAM", "gb": 64.0, "sys": 6.0},
        ],
        "has": {"comfy": True, "docker": True}, "details": {}, "ollamaTags": [], "tailscaleDns": "",
        "defaults": {"model": "qwen4-35b-a3b", "ctx": 64, "parallel": 2, "images": ["wai", "flux2"], "comfy": "existing"},
    }


def _probe_cpu_8gb():
    return {
        "name": "Mini PC, 8 GB RAM", "os": "Debian 12", "osKind": "linux", "arch": "x64",
        "host": "minipc", "ip": "192.168.1.50", "disk": 80.0, "accel": "cpu",
        "llamaTarget": "linux-cpu", "llama": {"build": "Linux x64, CPU", "mb": 28},
        "torch": "PyTorch for CPU", "svc": "systemd user unit",
        "svcPath": "~/.config/systemd/user/shiel-app.service",
        "pools": [{"id": "ram", "label": "System RAM", "gb": 8.0, "sys": 3.0}],
        "has": {}, "details": {}, "ollamaTags": [], "tailscaleDns": "",
        "defaults": {"model": "qwen3.5-4b", "ctx": 16, "parallel": 1, "images": [], "comfy": "install"},
    }


def _mac(gb, bandwidth=None):
    p = _probe_mac_64()
    p["ollamaTags"] = []
    p["pools"] = [{"id": "main", "label": "Unified memory", "gb": float(gb), "sys": round(min(8.0, max(3.5, gb * 0.14)), 1)}]
    p["defaults"] = hwprobe.recommend_defaults(dict(p, memBandwidthGBs=bandwidth), CATALOG)
    if bandwidth:
        p["memBandwidthGBs"] = bandwidth
    return p


def _nvidia(vram, ram):
    p = _probe_rtx_4090()
    p["pools"] = [{"id": "vram", "label": "GPU memory", "gb": float(vram), "sys": 0.8},
                  {"id": "ram", "label": "System RAM", "gb": float(ram), "sys": 6.0}]
    p["defaults"] = hwprobe.recommend_defaults(p, CATALOG)
    return p


def _cpu_linux(ram):
    p = _probe_cpu_8gb()
    p["pools"] = [{"id": "ram", "label": "System RAM", "gb": float(ram), "sys": 3.0}]
    p["defaults"] = hwprobe.recommend_defaults(p, CATALOG)
    return p


class TestHwProbe(unittest.TestCase):
    def test_parsers(self):
        nv = hwprobe.parse_nvidia_smi("NVIDIA GeForce RTX 4090, 24564, 570.12\n")
        self.assertEqual(len(nv), 1)
        self.assertEqual(nv[0]["name"], "NVIDIA GeForce RTX 4090")
        self.assertAlmostEqual(nv[0]["vram_gb"], 24.0, delta=0.2)
        self.assertEqual(hwprobe.parse_cuda_version("| CUDA Version: 12.8 |"), "12.8")

        mac = hwprobe.parse_ioreg_gpu_info('+-o AGXAccelerator\n  "model" = "Apple M1 Max"\n  "gpu-core-count" = 32\n')
        self.assertEqual(mac["cores"], 32)
        self.assertEqual(mac["name"], "Apple M1 Max")

        tags = hwprobe.parse_ollama_tags({"models": [{"name": "qwen3:8b", "size": 5 * 1024 ** 3}]})
        self.assertEqual(tags, [{"tag": "qwen3:8b", "gb": 5.0}])

        self.assertTrue(hwprobe.parse_node_version("v22.12.0")["ok"])
        self.assertFalse(hwprobe.parse_node_version("v18.19.1")["ok"])

        ts = hwprobe.parse_tailscale_status({"BackendState": "Running", "Self": {"DNSName": "box.tail.ts.net."}})
        self.assertTrue(ts["logged_in"])
        self.assertEqual(ts["dns_name"], "box.tail.ts.net")

        self.assertAlmostEqual(hwprobe.parse_meminfo_total_gb("MemTotal:       33554432 kB\n"), 32.0, delta=0.1)
        wgpus = hwprobe.parse_windows_wmi_gpus('{"Name": "AMD Radeon RX 7900 XTX", "AdapterRAM": 25769803776}')
        self.assertEqual(wgpus[0]["vendor"], "amd")
        self.assertEqual(wgpus[0]["vram_gb"], 24.0)

    def test_recommend_defaults(self):
        d_mac = hwprobe.recommend_defaults({"accel": "mac", "pools": [{"id": "main", "gb": 64}], "has": {}})
        self.assertEqual(d_mac["model"], "qwen4-35b-a3b")
        d_cpu = hwprobe.recommend_defaults({"accel": "cpu", "pools": [{"id": "ram", "gb": 8}], "has": {}})
        self.assertEqual(d_cpu["model"], "qwen3.5-4b")
        self.assertEqual(d_cpu["images"], [])


class TestSetupPlan(unittest.TestCase):
    def test_allowed_urls(self):
        self.assertTrue(setup_plan.check_allowed_url("https://github.com/ggml-org/llama.cpp/releases", CATALOG))
        self.assertTrue(setup_plan.check_allowed_url("https://cdn-lfs-us-1.hf.co/file.gguf", CATALOG))
        self.assertFalse(setup_plan.check_allowed_url("http://github.com/file", CATALOG))
        self.assertFalse(setup_plan.check_allowed_url("https://evil-github.com/file", CATALOG))
        self.assertFalse(setup_plan.check_allowed_url("https://example.com/model.gguf", CATALOG))

    def test_express_mac_and_ollama_and_tiny_cpu(self):
        mac = _probe_mac_64()
        ex = setup_plan.express_choices(mac, CATALOG, use_ollama=False)
        self.assertEqual(setup_plan.validate_choices(mac, ex, CATALOG), "")
        plan = setup_plan.build_plan(mac, ex, CATALOG)
        kinds = [a["kind"] for a in plan["actions"]]
        self.assertIn("llama_download", kinds)
        self.assertIn("model_download", kinds)
        self.assertIn("write_config", kinds)
        self.assertIn("install_services", kinds)
        self.assertIn("health_check", kinds)
        self.assertTrue(plan["disk_ok"])

        ex_ol = setup_plan.express_choices(mac, CATALOG, use_ollama=True)
        plan_ol = setup_plan.build_plan(mac, ex_ol, CATALOG)
        self.assertEqual(plan_ol["total_gb"], 0.0)
        self.assertEqual(plan_ol["upstream"], "http://127.0.0.1:11434")

        tiny = _probe_cpu_8gb()
        ex_tiny = setup_plan.express_choices(tiny, CATALOG)
        self.assertEqual(ex_tiny["model"], "qwen3.5-4b")
        self.assertEqual(setup_plan.validate_choices(tiny, ex_tiny, CATALOG), "")

    def test_express_prefers_good_quant_of_smaller_model(self):
        good = [q["q"] for q in CATALOG["quants"]][:4]
        all_q = [q["q"] for q in CATALOG["quants"]]
        express_ids = [m["id"] for m in setup_plan.express_models(CATALOG)]
        for legacy in ("qwen3-30b-a3b", "gemma3-27b", "qwen3-8b", "qwen3-4b"):
            self.assertNotIn(legacy, express_ids)

        def some_good_fits(p):
            for m in setup_plan.express_models(CATALOG):
                for ctx in CATALOG["context_sizes"]:
                    t = {"backend": "managed", "model": m["id"], "ctx": ctx, "parallel": 1, "vision": bool(m.get("vision"))}
                    if any(setup_plan.fit_of_quant(p, t, CATALOG, q) in ("ok", "tight", "offload") for q in good):
                        return True
            return False

        # machine -> (expected model, exact quant or None)
        cases = [
            ("mac8", _mac(8), "qwen3.5-4b", None),          # Gemma 4 E4B (5 GB file) doesn't fit 8 GB of shared memory
            ("mac16", _mac(16), "qwen3.5-9b", "Q4_K_M"),
            ("mac24", _mac(24), "qwen3.5-9b", "Q4_K_M"),
            ("mac32", _mac(32), "gemma-4-26b-a4b", "Q4_K_M"),
            ("mac36", _mac(36), "gemma-4-26b-a4b", "Q4_K_M"),
            ("mac48", _mac(48), "qwen4-35b-a3b", None),
            ("mac64", _mac(64), "qwen4-35b-a3b", "Q4_K_M"),
            ("rtx4090", _probe_rtx_4090(), "qwen4-35b-a3b", None),
        ]
        for name, p, want_model, want_quant in cases:
            with self.subTest(machine=name):
                ex = setup_plan.express_choices(p, CATALOG, use_ollama=False)
                fit = setup_plan.fit_of_quant(p, ex, CATALOG, ex["quant"])
                err = setup_plan.validate_choices(p, ex, CATALOG)
                self.assertFalse(ex["tooSmall"], (name, ex))
                self.assertEqual(err, "", (name, ex))
                self.assertIn(fit, ("ok", "offload", "tight"), (name, ex))
                self.assertEqual(ex["model"], want_model, (name, ex["quant"], ex["ctx"]))
                self.assertIn(ex["quant"], all_q)
                if some_good_fits(p):
                    self.assertNotEqual(ex["quant"], "IQ2_M")
                if want_quant:
                    self.assertEqual(ex["quant"], want_quant)
                if name == "mac64":
                    self.assertGreaterEqual(ex["ctx"], 64)

        # A computer too small for even the smallest model says so.
        p4 = dict(_mac(4), ollamaTags=[{"tag": "qwen3:1.7b", "gb": 1.4}])
        ex4 = setup_plan.express_choices(p4, CATALOG, use_ollama=False)
        self.assertTrue(ex4["tooSmall"])
        self.assertIn("enough memory", setup_plan.validate_choices(p4, ex4, CATALOG))
        # ...and the flag doesn't block a later choice that does fit.
        self.assertEqual(setup_plan.validate_choices(p4, dict(ex4, backend="ollama", ollamaTag="qwen3:1.7b"), CATALOG), "")

    def test_express_by_nvidia_vram_and_cpu(self):
        # (vram GB, RAM GB) -> model; the fit machinery decides the quant and context
        for vram, ram, want in [(8, 16, "qwen3.5-4b"), (12, 32, "qwen3.5-9b"), (16, 32, "qwen3.5-9b"),
                                (24, 64, "qwen4-35b-a3b")]:
            with self.subTest(vram=vram):
                p = _nvidia(vram, ram)
                ex = setup_plan.express_choices(p, CATALOG)
                self.assertFalse(ex["tooSmall"], ex)
                self.assertEqual(setup_plan.validate_choices(p, ex, CATALOG), "")
                self.assertEqual(ex["model"], want, (ex["quant"], ex["ctx"]))
                self.assertEqual(hwprobe.recommend_defaults(p, CATALOG)["model"],
                                 want if vram != 8 else "gemma-4-e4b")   # hwprobe's static fallback for under 10 GB
        # No graphics card: the 4B model, which answers fastest on a processor.
        p = _cpu_linux(16)
        ex = setup_plan.express_choices(p, CATALOG)
        self.assertEqual(ex["model"], "qwen3.5-4b")
        self.assertEqual(setup_plan.validate_choices(p, ex, CATALOG), "")
        self.assertEqual(hwprobe.recommend_defaults(p, CATALOG)["model"], "qwen3.5-4b")
        # CPU-only keeps K-quants ahead of I-quants.
        self.assertFalse(setup_plan.is_iquant(ex["quant"]))

    def test_gemma_12b_kv_estimate_uses_f16(self):
        m12 = setup_plan._find_model("gemma-4-12b", {}, CATALOG)
        self.assertEqual(m12.get("kv_type"), "f16")
        q9 = setup_plan._find_model("qwen3.5-9b", {}, CATALOG)
        self.assertNotIn("kv_type", q9)
        def ctx_gb(m, kv=None):
            return setup_plan.llm_parts(m, "Q4_K_M", 32, 1, False, False, CATALOG, kv_type=kv)["ctx"]
        default = ctx_gb(m12)
        self.assertEqual(default, ctx_gb(m12, "f16"))
        self.assertGreater(default, ctx_gb(m12, "q8_0"))
        # An explicit kvType choice beats the model's own type; other models keep q8_0.
        self.assertAlmostEqual(ctx_gb(m12, "q8_0"), setup_plan.kv_cache_gb(m12, 32, 1, "q8_0"), places=1)
        self.assertEqual(ctx_gb(q9), ctx_gb(q9, "q8_0"))
        p = _mac(16, bandwidth=400)
        base = dict(setup_plan.express_choices(p, CATALOG), model="gemma-4-12b", ctx=32, parallel=1)
        kv = lambda c: next(a["params"]["llama_run"]["kv_type"] for a in setup_plan.build_plan(p, c, CATALOG)["actions"]
                            if a["kind"] == "write_config")
        self.assertEqual(kv(base), "f16")
        self.assertEqual(kv(dict(base, kvType="q8_0")), "q8_0")
        self.assertEqual(kv(dict(base, model="qwen3.5-9b")), "q8_0")

    def test_headless_5_8gb_cpu_takes_the_roomier_iquant_not_a_zero_free_k_quant(self):
        # Q3_K_M at 8K leaves 0.00 GB free here; IQ2_M of the same model leaves the 0.4 GB floor.
        p = _probe_cpu_8gb()
        p["pools"] = [{"id": "ram", "label": "System RAM", "gb": 5.8, "sys": 2.0}]
        p["defaults"] = hwprobe.recommend_defaults(p, CATALOG)
        c = setup_plan.express_choices(p, CATALOG)
        self.assertFalse(c.get("tooSmall"))
        self.assertEqual((c["model"], c["quant"], c["ctx"]), ("qwen3.5-4b", "IQ2_M", 8))
        self.assertEqual(setup_plan.validate_choices(p, c, CATALOG), "")
        plan = setup_plan.build_plan(p, c, CATALOG)
        self.assertEqual(plan["notes"], [setup_plan.SLOW_IQUANT_NOTE])
        lay = setup_plan.fit_layout(p, c, CATALOG, quant=c["quant"], with_images=False)
        self.assertGreaterEqual(min(x["free"] for x in lay["pools"]), 0.4)

    def test_sixteen_gb_picks_by_memory_bandwidth(self):
        # Gemma 4 12B decodes ~26 tok/s at 400 GB/s with an f16 KV cache (2026-12-11 rerun); the catalog wants 10 tok/s before it takes the 16 GB pick, so about 154 GB/s.
        m12 = setup_plan._find_model("gemma-4-12b", {}, CATALOG)
        self.assertAlmostEqual(setup_plan.est_decode_tok_s(m12, 400), 26.0, places=1)
        self.assertAlmostEqual(setup_plan.est_decode_tok_s(m12, 120), 7.8, places=1)   # a base M4 Mac
        self.assertIsNone(setup_plan.est_decode_tok_s(m12, None))
        for bw, want in [(None, "qwen3.5-9b"), (120, "qwen3.5-9b"), (150, "qwen3.5-9b"), (153, "qwen3.5-9b"),
                         (155, "gemma-4-12b"), (175, "gemma-4-12b"), (200, "gemma-4-12b"), (273, "gemma-4-12b"), (400, "gemma-4-12b")]:
            with self.subTest(bandwidth=bw):
                p = _mac(16, bandwidth=bw)
                ex = setup_plan.express_choices(p, CATALOG)
                self.assertEqual(ex["model"], want)
                self.assertEqual(setup_plan.validate_choices(p, ex, CATALOG), "")
                self.assertEqual(hwprobe.recommend_defaults(p, CATALOG)["model"], want)
        # The other one is always offered as a tier: "smarter" (12B) or "faster" (9B).
        by = {t["tier"]: t["choices"]["model"] for t in setup_plan.express_tiers(_mac(16), CATALOG)}
        self.assertEqual(by, {"faster": "gemma-4-e4b", "balanced": "qwen3.5-9b", "smarter": "gemma-4-12b"})
        by = {t["tier"]: t["choices"]["model"] for t in setup_plan.express_tiers(_mac(16, bandwidth=400), CATALOG)}
        self.assertEqual(by, {"faster": "qwen3.5-9b", "balanced": "gemma-4-12b"})
        # Bandwidth never lifts 12B above the 26B-A4B on a computer that holds both.
        self.assertEqual(setup_plan.express_choices(_mac(32, bandwidth=400), CATALOG)["model"], "gemma-4-26b-a4b")

    def test_apple_bandwidth_table(self):
        for chip, cores, want in [("Apple M1 Max", 32, 400), ("Apple M4", 10, 120), ("Apple M4 Pro", 20, 273),
                                  ("Apple M3 Max", 30, 300), ("Apple M3 Max", 40, 400), ("Apple M2", None, 100),
                                  ("Apple M5", 10, None), ("Intel(R) Core(TM) i7-9750H", None, None), ("", None, None)]:
            self.assertEqual(hwprobe.apple_bandwidth_gbs(chip, cores), want, chip)

    def test_legacy_models_are_hidden_but_resolve(self):
        legacy = {m["id"] for m in CATALOG["chat_models"] if m.get("legacy")}
        self.assertEqual(legacy, {"qwen3-30b-a3b", "gemma3-27b", "qwen3-8b", "qwen3-4b"})
        listed = [m["id"] for m in setup_plan.chat_models(CATALOG)]
        self.assertEqual(listed, ["qwen3.5-4b", "gemma-4-e4b", "qwen3.5-9b", "gemma-4-12b", "gemma-4-26b-a4b", "qwen4-35b-a3b"])
        self.assertEqual([m["id"] for m in setup_plan.ranked_models(None, CATALOG)],
                         ["qwen4-35b-a3b", "gemma-4-26b-a4b", "qwen3.5-9b", "gemma-4-12b", "gemma-4-e4b", "qwen3.5-4b"])
        for mid in legacy:
            self.assertEqual(setup_plan._find_model(mid, {}, CATALOG)["id"], mid)
            self.assertNotIn(mid, [m["id"] for m in setup_plan.ranked_models(None, CATALOG)])
        # An unknown id resolves to the top-ranked model, not to a legacy one.
        self.assertEqual(setup_plan._find_model("nope", {}, CATALOG)["id"], "qwen4-35b-a3b")
        # Radiance still lists them, so an existing install on one keeps its engine.
        self.assertIn("qwen3-8b", CATALOG["inference_engines"]["radiance-rocm"]["models"])

    def test_new_catalog_entries_are_complete(self):
        for m in setup_plan.chat_models(CATALOG):
            with self.subTest(model=m["id"]):
                self.assertIsInstance(m.get("rank"), int)
                self.assertIn("kvBytesPerToken", m["kv"])
                self.assertTrue(m["desc"] and not m["desc"].endswith("  "))
                if m["id"] == "qwen4-35b-a3b":
                    continue
                self.assertEqual(m["license"], "Apache-2.0")
                self.assertTrue(m["commercial_ok"])
                self.assertTrue(m["repo"].startswith("unsloth/"))
                for q in [x["q"] for x in CATALOG["quants"]]:
                    f = m["files"][q]
                    self.assertGreater(f["bytes"], 1e9)
                    self.assertAlmostEqual(f["gb"], f["bytes"] / 1024 ** 3, places=2)
                    self.assertTrue(f["files"][0]["path"].endswith(".gguf"))
        # The real Q4_K_M files (sizes from the Hugging Face listings) drive the memory estimate.
        e4 = setup_plan._find_model("gemma-4-e4b", {}, CATALOG)
        self.assertAlmostEqual(setup_plan.llm_parts(e4, "Q4_K_M", 8, 1, False, False, CATALOG)["file"], 4.64, places=2)
        # Each download resolves to the file named in the catalog.
        for mid, q, want in [("gemma-4-26b-a4b", "Q4_K_M", "gemma-4-26B-A4B-it-UD-Q4_K_M.gguf"),
                             ("gemma-4-26b-a4b", "Q8_0", "gemma-4-26B-A4B-it-Q8_0.gguf"),
                             ("qwen3.5-4b", "Q6_K", "Qwen3.5-4B-Q6_K.gguf")]:
            m = setup_plan._find_model(mid, {}, CATALOG)
            entries = [{"type": "file", "path": x["path"], "size": 1} for x in
                       [f for fs in m["files"].values() for f in fs["files"]] + [{"path": "mmproj-F16.gguf"}, {"path": "Qwen3.5-4B-UD-Q6_K_XL.gguf"}]]
            self.assertEqual(setup_apply.select_gguf_files(entries, q)[0]["path"], want)

    def test_gemma4_keeps_its_own_chat_template(self):
        from shiel.runtime import chat_templates
        gemma3 = "{{ '<start_of_turn>user\n' }}{{ messages }}{{ '<end_of_turn>' }}"
        gemma4 = "{%- macro format_tool(tool) -%}tool{%- endmacro -%}<|turn>user\n{{ messages }}<turn|>"
        self.assertEqual(chat_templates.family_of(gemma3), "gemma3")
        self.assertEqual(chat_templates.family_of(gemma4), "")

    def test_express_prefers_local_good_quant(self):
        p = _probe_mac_64()
        m = setup_plan._find_model("qwen4-35b-a3b", {}, CATALOG)
        gb = m["files"]["Q4_K_M"]["gb"] if (m.get("files") or {}).get("Q4_K_M", {}).get("gb") else 33.6
        p["localGguf"] = [{"path": "/hf/Qwen4-35B-A3B-Q4_K_M.gguf", "file": "Qwen4-35B-A3B-Q4_K_M.gguf",
                           "name": "Qwen4-35B-A3B-Q4_K_M", "sizeBytes": int(gb * 1024 ** 3), "source": "hf",
                           "repo": "Qwen/Qwen4-35B-A3B-GGUF", "quant": "Q4_K_M", "isMmproj": False}]
        ex = setup_plan.express_choices(p, CATALOG, use_ollama=False)
        self.assertEqual((ex["model"], ex["quant"]), ("qwen4-35b-a3b", "Q4_K_M"))

    def test_rtx_moe_offload_and_validation(self):
        rtx = _probe_rtx_4090()
        choices = setup_plan.express_choices(rtx, CATALOG)
        lay = setup_plan.fit_layout(rtx, choices, CATALOG)
        # 35B MoE overflows 24 GB VRAM into 64 GB RAM as expert offload
        self.assertIn(lay["mode"], ("ok", "offload"))

        bad_cf = {**choices, "access": "cloudflare", "cfDomain": "", "cfAud": ""}
        self.assertTrue(setup_plan.validate_choices(rtx, bad_cf, CATALOG))

        bad_img = {**choices, "wantImages": True, "images": ["flux2"], "licenses": [], "comfy": "existing"}
        self.assertIn("license", setup_plan.validate_choices(rtx, bad_img, CATALOG).lower())


class TestSetupApply(unittest.TestCase):
    def test_gguf_and_release_matching(self):
        assets = [
            {"name": "llama-b7311-bin-ubuntu-x64.tar.gz", "browser_download_url": "https://github.com/a"},
            {"name": "llama-b7311-bin-macos-arm64.tar.gz", "browser_download_url": "https://github.com/b"},
        ]
        m = setup_apply.match_release_asset(assets, CATALOG["llama_cpp"]["targets"]["mac-arm64"]["patterns"])
        self.assertEqual(m["name"], "llama-b7311-bin-macos-arm64.tar.gz")

        tree = [
            {"type": "file", "path": "model-Q4_K_M-00001-of-00002.gguf", "lfs": {"size": 100, "oid": "a" * 64}},
            {"type": "file", "path": "model-Q4_K_M-00002-of-00002.gguf", "lfs": {"size": 200, "oid": "b" * 64}},
            {"type": "file", "path": "mmproj-F16.gguf", "lfs": {"size": 50, "oid": "c" * 64}},
        ]
        shards = setup_apply.select_gguf_files(tree, "Q4_K_M")
        self.assertEqual(len(shards), 2)
        self.assertEqual(shards[0]["sha256"], "a" * 64)
        mm = setup_apply.select_mmproj_file(tree)
        self.assertEqual(mm["path"], "mmproj-F16.gguf")

    def test_download_resume_and_sha256(self):
        payload = b"0123456789abcdef" * 4096
        expected = hashlib.sha256(payload).hexdigest()

        class RangeHandler(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_GET(self):
                rng = self.headers.get("Range")
                if rng and rng.startswith("bytes="):
                    start = int(rng.split("=")[1].split("-")[0])
                    part = payload[start:]
                    self.send_response(206)
                    self.send_header("Content-Length", str(len(part)))
                    self.end_headers()
                    self.wfile.write(part)
                else:
                    self.send_response(200)
                    self.send_header("Content-Length", str(len(payload)))
                    self.end_headers()
                    self.wfile.write(payload)

        srv = HTTPServer(("127.0.0.1", 0), RangeHandler)
        t = threading.Thread(target=srv.serve_forever, daemon=True)
        t.start()
        try:
            url = f"http://127.0.0.1:{srv.server_address[1]}/model.gguf"
            with tempfile.TemporaryDirectory() as td:
                dest = os.path.join(td, "model.gguf")
                # Pre-seed partial file to test HTTP 206 resume
                with open(dest + ".part", "wb") as f:
                    f.write(payload[:1000])
                setup_apply.download_file(url, dest, expected_sha256=expected, catalog=None)
                with open(dest, "rb") as f:
                    self.assertEqual(f.read(), payload)

                # Bad checksum fails and removes .part
                dest2 = os.path.join(td, "bad.gguf")
                with self.assertRaises(RuntimeError):
                    setup_apply.download_file(url, dest2, expected_sha256="0" * 64, catalog=None)
                self.assertFalse(os.path.exists(dest2))
                self.assertFalse(os.path.exists(dest2 + ".part"))
        finally:
            srv.shutdown()
            srv.server_close()

    def test_extract_blocks_traversal(self):
        with tempfile.TemporaryDirectory() as td:
            zpath = os.path.join(td, "evil.zip")
            with zipfile.ZipFile(zpath, "w") as zf:
                zf.writestr("../../outside.txt", "nope")
            with self.assertRaises(RuntimeError):
                setup_apply.extract_archive(zpath, os.path.join(td, "out"))

    def test_service_templates(self):
        xml = setup_apply.render_launchd_plist("local.shiel.app", ["/usr/bin/python3", "server.py"], "/tmp/w.log", "/app", {"SHIEL_CONFIG_DIR": "/cfg"})
        parsed = plistlib.loads(xml)
        self.assertEqual(parsed["Label"], "local.shiel.app")
        self.assertEqual(parsed["EnvironmentVariables"]["SHIEL_CONFIG_DIR"], "/cfg")

        unit = setup_apply.render_systemd_unit("Shiel", "/app/venv/bin/python /app/server.py", "/app", env={"SHIEL_CONFIG_DIR": "/cfg"})
        self.assertIn('Environment="SHIEL_CONFIG_DIR=/cfg"', unit)
        self.assertIn("ExecStart=/app/venv/bin/python /app/server.py", unit)

    def test_install_job_writes_config_and_retries(self):
        probe = _probe_mac_64()
        choices = setup_plan.express_choices(probe, CATALOG, use_ollama=True)
        choices["autostart"] = False
        plan = setup_plan.build_plan(probe, choices, CATALOG)
        # Keep only api_key + write_config + failing-then-passing step for fast hermetic test
        with tempfile.TemporaryDirectory() as td:
            paths = setup_apply.default_paths(app_dir=td, config_dir=os.path.join(td, "cfg"), home=td)
            test_plan = {
                **plan,
                "actions": [
                    {"id": "key", "kind": "api_key", "what": "Create key", "detail": "", "gb": 0.0, "params": {"mode": "generate"}},
                    {"id": "save", "kind": "write_config", "what": "Save config", "detail": "", "gb": 0.0,
                     "params": next(a["params"] for a in plan["actions"] if a["kind"] == "write_config")},
                    {"id": "flaky", "kind": "noop", "what": "Flaky step", "detail": "", "gb": 0.0, "params": {}},
                ],
            }
            calls = {"n": 0}
            job = setup_apply.InstallJob(test_plan, probe, CATALOG, paths=paths)
            orig_exec = job._execute

            def wrapped_exec(idx, item):
                if item["id"] == "flaky" and calls["n"] == 0:
                    calls["n"] += 1
                    raise RuntimeError("temporary network blip")
                return orig_exec(idx, item)

            job._execute = wrapped_exec
            q = job.subscribe()
            job.start()
            for _ in range(600):   # up to 30 s: a busy computer is slow here
                if not job.snapshot()["running"]:
                    break
                time.sleep(0.05)
            snap = job.snapshot()
            self.assertTrue(snap["failed"])
            self.assertEqual(snap["items"][2]["state"], "fail")

            # Config & secret key were written properly
            key_file = os.path.join(paths["config_dir"], "api-key")
            self.assertTrue(os.path.isfile(key_file))
            with open(os.path.join(paths["config_dir"], "webui.json"), encoding="utf-8") as f:
                webui = json.load(f)
            self.assertEqual(webui["upstream"], "http://127.0.0.1:11434")
            with open(os.path.join(paths["config_dir"], "stack.json"), encoding="utf-8") as f:
                stack = json.load(f)
            self.assertEqual(stack["backend"], "ollama")

            # Retry step 2 succeeds
            self.assertTrue(job.retry(2))
            for _ in range(600):   # up to 30 s: a busy computer is slow here
                if not job.snapshot()["running"]:
                    break
                time.sleep(0.05)
            self.assertTrue(job.snapshot()["done"])
            job.unsubscribe(q)


class TestSetupServer(unittest.TestCase):
    def test_auth_state_plan_and_shutdown(self):
        with tempfile.TemporaryDirectory() as td:
            paths = setup_apply.default_paths(app_dir=ROOT, config_dir=os.path.join(td, "cfg"), home=td)
            state = setup_server.SetupState(paths=paths, catalog=CATALOG, probe_fn=_probe_mac_64, token="secret-tok-123")
            srv, _ = setup_server.start_server("127.0.0.1", 0, state=state)
            port = srv.server_address[1]
            t = threading.Thread(target=srv.serve_forever, daemon=True)
            t.start()
            try:
                # 1. Unauthenticated rejected
                conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
                conn.request("GET", "/api/setup/state")
                self.assertEqual(conn.getresponse().status, 403)
                conn.close()

                # 2. One-time ?t= sets HttpOnly cookie & redirects to /setup
                conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
                conn.request("GET", "/setup?t=secret-tok-123")
                r = conn.getresponse()
                r.read()
                self.assertEqual(r.status, 302)
                self.assertIn("shiel_setup=secret-tok-123", r.getheader("Set-Cookie") or "")
                self.assertIn("HttpOnly", r.getheader("Set-Cookie") or "")
                conn.close()

                # 3. X-Setup-Token header accesses /api/setup/state (used by Tauri gateway)
                req = urllib.request.Request(f"http://127.0.0.1:{port}/api/setup/state", headers={"X-Setup-Token": "secret-tok-123"})
                with urllib.request.urlopen(req, timeout=5) as resp:
                    data = json.loads(resp.read().decode("utf-8"))
                self.assertTrue(data["live"])
                self.assertEqual(data["probe"]["accel"], "mac")
                self.assertIn("express", data)
                self.assertIsNotNone(data["expressOllama"])

                # 4. comfy_dir connectivity test
                comfy = os.path.join(td, "ComfyUI")
                os.makedirs(os.path.join(comfy, "comfy"))
                open(os.path.join(comfy, "main.py"), "w").close()
                req = urllib.request.Request(
                    f"http://127.0.0.1:{port}/api/setup/test",
                    data=json.dumps({"kind": "comfy_dir", "dir": comfy}).encode(),
                    headers={"X-Setup-Token": "secret-tok-123", "Content-Type": "application/json"},
                )
                with urllib.request.urlopen(req, timeout=5) as resp:
                    tres = json.loads(resp.read().decode("utf-8"))
                self.assertTrue(tres["ok"])

                # 5. Shutdown endpoint
                req = urllib.request.Request(
                    f"http://127.0.0.1:{port}/api/setup/shutdown",
                    data=b"{}",
                    headers={"X-Setup-Token": "secret-tok-123", "Content-Type": "application/json"},
                )
                with urllib.request.urlopen(req, timeout=5) as resp:
                    self.assertEqual(resp.status, 200)
                t.join(timeout=3)
            finally:
                srv.server_close()

    def test_json_ready_cli_handoff(self):
        with tempfile.TemporaryDirectory() as td:
            proc = subprocess.Popen(
                [sys.executable, "-I", os.path.join(ROOT, "setup_server.py"), "--port", "0", "--json-ready", "--config-dir", td],
                stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
            )
            try:
                line = proc.stdout.readline().strip()
                info = json.loads(line)
                self.assertTrue(info["ready"])
                self.assertGreater(info["port"], 0)
                self.assertTrue(info["token"])
                req = urllib.request.Request(
                    f"http://127.0.0.1:{info['port']}/api/setup/shutdown",
                    data=b"{}",
                    headers={"X-Setup-Token": info["token"], "Content-Type": "application/json"},
                )
                with urllib.request.urlopen(req, timeout=5) as r:
                    self.assertEqual(r.status, 200)
                proc.wait(timeout=5)
            finally:
                if proc.poll() is None:
                    proc.kill()
                    proc.wait()
                if proc.stdout:
                    proc.stdout.close()
                if proc.stderr:
                    proc.stderr.close()


# ====================================================================================
# Runtime handoff: wizard opens before Shiel's venv exists (bundled wizard, SHIEL_APP_DIR,
# "Prepare Shiel runtime" step, install.sh/install.ps1 bootstrap lock).
# ====================================================================================

def _make_runtime(app_dir, status="ok"):
    os.makedirs(os.path.join(app_dir, "venv", "bin"), exist_ok=True)
    open(os.path.join(app_dir, "venv", "bin", "python"), "w").close()
    open(os.path.join(app_dir, "server.py"), "w").close()
    if status is not None:
        _, status_file, _ = setup_apply.bootstrap_lock_paths(app_dir)
        with open(status_file, "w") as f:
            f.write(status + "\n")


def _dead_pid():
    p = subprocess.Popen([sys.executable, "-c", "pass"])
    p.wait()
    return p.pid


class TestRuntimeHandoff(unittest.TestCase):
    def test_lock_paths_match_install_scripts(self):
        lock, status, log = setup_apply.bootstrap_lock_paths("/home/u/.local/share/shiel-app/")
        self.assertEqual(lock, "/home/u/.local/share/.shiel-app.bootstrap.lock")
        self.assertEqual(status, "/home/u/.local/share/.shiel-app.bootstrap.status")
        self.assertEqual(log, "/home/u/.local/share/.shiel-app.bootstrap.log")
        with open(os.path.join(ROOT, "install.sh"), encoding="utf-8") as f:
            self.assertIn('LOCK_BASE="$(dirname "$APP_DIR")/.$(basename "$APP_DIR").bootstrap"', f.read())
        with open(os.path.join(ROOT, "install.ps1"), encoding="utf-8") as f:
            self.assertIn('("." + (Split-Path -Leaf $AppDir) + ".bootstrap")', f.read())

    def test_runtime_ready_and_bootstrap_lock_states(self):
        with tempfile.TemporaryDirectory() as td:
            app = os.path.join(td, "shiel-app")
            self.assertFalse(setup_apply.runtime_ready(app))          # nothing yet
            _make_runtime(app, status=None)
            self.assertTrue(setup_apply.runtime_ready(app))           # legacy install, no status file
            _make_runtime(app, status="fail 1")
            self.assertFalse(setup_apply.runtime_ready(app))
            _make_runtime(app, status="running 123")
            self.assertFalse(setup_apply.runtime_ready(app))          # crashed mid-bootstrap
            _make_runtime(app, status="ok")
            self.assertTrue(setup_apply.runtime_ready(app))

            lock, _, _ = setup_apply.bootstrap_lock_paths(app)
            os.mkdir(lock)
            # Fresh lock without a PID yet -> in progress; an old one -> stale
            self.assertTrue(setup_apply.bootstrap_in_progress(app))
            self.assertFalse(setup_apply.bootstrap_in_progress(app, now=time.time() + 60))
            with open(os.path.join(lock, "pid"), "w") as f:
                f.write(str(os.getpid()))
            self.assertTrue(setup_apply.bootstrap_in_progress(app))
            self.assertFalse(setup_apply.runtime_ready(app))
            with open(os.path.join(lock, "pid"), "w") as f:
                f.write(str(_dead_pid()))
            self.assertFalse(setup_apply.bootstrap_in_progress(app))

    def test_prepare_runtime_waits_for_inflight_bootstrap(self):
        with tempfile.TemporaryDirectory() as td:
            app = os.path.join(td, "shiel-app")
            lock, status_file, log_file = setup_apply.bootstrap_lock_paths(app)
            os.mkdir(lock)
            with open(os.path.join(lock, "pid"), "w") as f:
                f.write(str(os.getpid()))
            with open(log_file, "w") as f:
                f.write("\x1b[1m==>\x1b[0m Setting up Shiel's private Python environment\n")

            def finish():
                time.sleep(0.3)
                _make_runtime(app, status="ok")
                os.remove(os.path.join(lock, "pid"))
                os.rmdir(lock)

            threading.Thread(target=finish, daemon=True).start()
            lines = []

            def no_popen(*a, **k):
                raise AssertionError("must not start a second bootstrap")

            t0 = time.time()
            setup_apply.prepare_runtime(app, "/nonexistent/install.sh", lines.append, popen=no_popen, poll_s=0.05)
            self.assertGreaterEqual(time.time() - t0, 0.25)
            self.assertTrue(any("Waiting for Shiel Desktop" in ln for ln in lines))
            self.assertTrue(any("Setting up Shiel's private Python environment" in ln for ln in lines))
            self.assertTrue(setup_apply.runtime_ready(app))

    @unittest.skipIf(sys.platform == "win32", "bash script")
    def test_prepare_runtime_runs_script_and_surfaces_failure(self):
        with tempfile.TemporaryDirectory() as td:
            app = os.path.join(td, "shiel-app")
            bad = os.path.join(td, "bad.sh")
            with open(bad, "w") as f:
                f.write('echo "==> Installing uv"\necho "uv: network unreachable" >&2\nexit 3\n')
            lines = []
            with self.assertRaises(RuntimeError) as cm:
                setup_apply.prepare_runtime(app, bad, lines.append)
            self.assertIn("exit 3", str(cm.exception))
            self.assertIn("network unreachable", str(cm.exception))

            good = os.path.join(td, "good.sh")
            with open(good, "w") as f:
                f.write(
                    '[[ "$1" == "--bootstrap-only" && "$2" == "--app-dir" ]] || exit 9\n'
                    'mkdir -p "$3/venv/bin" && touch "$3/venv/bin/python" "$3/server.py"\n'
                    'echo ok > "$(dirname "$3")/.$(basename "$3").bootstrap.status"\n'
                    'echo "==> Shiel runtime ready"\n'
                )
            # A previous failure is retried, not trusted.
            _, status_file, _ = setup_apply.bootstrap_lock_paths(app)
            with open(status_file, "w") as f:
                f.write("fail 3\n")
            lines = []
            setup_apply.prepare_runtime(app, good, lines.append)
            self.assertTrue(setup_apply.runtime_ready(app))
            self.assertTrue(any("trying again" in ln for ln in lines))

    def test_install_job_runtime_step_runs_first_and_blocks_on_failure(self):
        probe = _probe_mac_64()
        plan = {"actions": [{"id": "next", "kind": "noop", "what": "Next step", "detail": "", "gb": 0.0, "params": {}}],
                "access_url": "http://127.0.0.1:8090"}
        with tempfile.TemporaryDirectory() as td:
            paths = setup_apply.default_paths(app_dir=os.path.join(td, "app"), config_dir=os.path.join(td, "cfg"), home=td)
            order = []

            def failing(app_dir, script, log):
                order.append(("runtime", app_dir))
                raise RuntimeError("Preparing the Shiel runtime failed (exit 1): no network")

            job = setup_apply.InstallJob(plan, probe, CATALOG, paths=paths, runtime={"script": None, "prepare": failing})
            self.assertEqual([i["kind"] for i in job.snapshot()["items"]], ["runtime", "noop"])
            self.assertEqual(job.snapshot()["items"][0]["what"], "Prepare Shiel runtime")
            job.start()
            for _ in range(100):
                if not job.snapshot()["running"]:
                    break
                time.sleep(0.02)
            snap = job.snapshot()
            self.assertEqual(snap["items"][0]["state"], "fail")
            self.assertIn("no network", snap["items"][0]["errDetail"])
            self.assertEqual(snap["items"][1]["state"], "wait")   # nothing ran past the runtime step
            self.assertEqual(order, [("runtime", paths["app_dir"])])

            job.runtime["prepare"] = lambda app_dir, script, log: order.append(("runtime-ok", app_dir))
            self.assertTrue(job.retry(0))
            for _ in range(100):
                if not job.snapshot()["running"]:
                    break
                time.sleep(0.02)
            self.assertTrue(job.snapshot()["done"])

            # Without `runtime`, plans are unchanged (existing installs / tests).
            plain = setup_apply.InstallJob(plan, probe, CATALOG, paths=paths)
            self.assertEqual([i["kind"] for i in plain.snapshot()["items"]], ["noop"])

    def test_setup_state_adds_runtime_step_only_when_needed(self):
        with tempfile.TemporaryDirectory() as td:
            app = os.path.join(td, "shiel-app")
            paths = setup_apply.default_paths(app_dir=app, config_dir=os.path.join(td, "cfg"), home=td)
            st = setup_server.SetupState(paths=paths, catalog=CATALOG, probe_fn=_probe_mac_64, token="t",
                                         async_probe=True, bootstrap_script="/x/install.sh")
            plan = {"actions": [], "access_url": "http://127.0.0.1:8090"}
            job = st.job_factory(plan, st.probe)
            self.assertEqual(job.runtime, {"script": "/x/install.sh"})
            payload_rt = st.runtime_payload()
            self.assertFalse(payload_rt["ready"])
            self.assertEqual(payload_rt["app_dir"], app)
            _make_runtime(app)
            self.assertIsNone(st.job_factory(plan, st.probe).runtime)

    def test_resolve_app_dir_and_static_dir(self):
        old = os.environ.pop("SHIEL_APP_DIR", None)
        try:
            self.assertEqual(setup_server.resolve_app_dir("/tmp/x-app"), os.path.abspath("/tmp/x-app"))
            os.environ["SHIEL_APP_DIR"] = "/tmp/env-app"
            self.assertEqual(setup_server.resolve_app_dir(), os.path.abspath("/tmp/env-app"))
            self.assertEqual(setup_server.resolve_app_dir("/tmp/cli-app"), os.path.abspath("/tmp/cli-app"))
            del os.environ["SHIEL_APP_DIR"]
            self.assertEqual(setup_server.resolve_app_dir(), ROOT)  # running from a checkout
        finally:
            os.environ.pop("SHIEL_APP_DIR", None)
            if old is not None:
                os.environ["SHIEL_APP_DIR"] = old
        self.assertEqual(setup_server.resolve_static_dir(), os.path.join(ROOT, "static"))
        with tempfile.TemporaryDirectory() as td:
            open(os.path.join(td, "setup.html"), "w").close()
            self.assertEqual(setup_server.resolve_static_dir(td), os.path.abspath(td))

    def test_bundled_wizard_runs_with_shiel_app_dir(self):
        """Shiel Desktop layout: <res>/wizard/*.py + <res>/static/, app dir not created yet."""
        bundled = ["setup_server.py", "setup_apply.py", "setup_plan.py", "engine_bench.py", "hwprobe.py", "hostos.py",
                   "filepicker.py", "gguf_header.py", "lora_gguf.py", "catalog.json"]
        with tempfile.TemporaryDirectory() as td:
            res = os.path.join(td, "res")
            os.makedirs(os.path.join(res, "wizard"))
            os.makedirs(os.path.join(res, "static"))
            for f in bundled:
                with open(os.path.join(ROOT, f), "rb") as src, open(os.path.join(res, "wizard", f), "wb") as dst:
                    dst.write(src.read())
            with open(os.path.join(res, "static", "setup.html"), "w") as f:
                f.write("<html>bundled wizard</html>")
            app = os.path.join(td, "apps", "shiel-app")
            env = {k: v for k, v in os.environ.items() if not k.startswith("SHIEL_")}
            env["SHIEL_APP_DIR"] = app
            t0 = time.time()
            proc = subprocess.Popen(
                [sys.executable, "-I", os.path.join(res, "wizard", "setup_server.py"), "--port", "0", "--json-ready",
                 "--config-dir", os.path.join(td, "cfg")],
                cwd=os.path.join(res, "wizard"), env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
            )
            try:
                info = json.loads(proc.stdout.readline())
                self.assertEqual(info["app_dir"], app)
                self.assertLess(time.time() - t0, 5.0)
                # static served from the bundled resources (../static), not from an app dir
                conn = http.client.HTTPConnection("127.0.0.1", info["port"], timeout=5)
                conn.request("GET", f"/setup?t={info['token']}")
                r = conn.getresponse()
                r.read()
                cookie = (r.getheader("Set-Cookie") or "").split(";")[0]
                conn.request("GET", "/setup", headers={"Cookie": cookie})
                r = conn.getresponse()
                self.assertIn(b"bundled wizard", r.read())
                conn.close()
                req = urllib.request.Request(f"http://127.0.0.1:{info['port']}/api/setup/state",
                                             headers={"X-Setup-Token": info["token"]})
                with urllib.request.urlopen(req, timeout=10) as resp:
                    data = json.loads(resp.read().decode("utf-8"))
                self.assertEqual(data["runtime"]["app_dir"], app)
                self.assertFalse(data["runtime"]["ready"])
                self.assertIn("accel", data["probe"])
                self.assertFalse(os.path.exists(app))  # the wizard itself never creates the app dir
            finally:
                proc.kill()
                proc.wait()
                proc.stdout.close()
                proc.stderr.close()


if __name__ == "__main__":
    unittest.main()
