"""Tests for shiel.runtime.registry: ModelSpec, memory estimation, RegistryStore, and discovery."""
import json
import os
import struct
import sys
import tempfile
import time
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import hermetic  # noqa: E402,F401

import gguf_header as gh  # noqa: E402
from shiel.runtime import registry  # noqa: E402


def _gguf_str(text):
    b = text.encode("utf-8")
    return struct.pack("<Q", len(b)) + b


def _write_synthetic_gguf(path, kv_pairs, pad_bytes=0):
    """Write a minimal valid GGUF v3 file with the given (key, val_type, raw_bytes) metadata."""
    chunks = [b"GGUF", struct.pack("<IQQ", 3, 0, len(kv_pairs))]
    for k, vtype, val in kv_pairs:
        chunks.append(_gguf_str(k))
        chunks.append(struct.pack("<I", vtype))
        if vtype == gh.T_STRING:
            chunks.append(_gguf_str(val))
        elif vtype == gh.T_UINT32:
            chunks.append(struct.pack("<I", int(val)))
        elif vtype == gh.T_ARRAY:
            et, items = val
            chunks.append(struct.pack("<IQ", et, len(items)))
            for it in items:
                chunks.append(struct.pack("<B" if et == gh.T_BOOL else "<I", int(it)))
        else:
            raise ValueError(f"unsupported test type {vtype}")
    data = b"".join(chunks)
    if pad_bytes > len(data):
        data += b"\x00" * (pad_bytes - len(data))
    with open(path, "wb") as f:
        f.write(data)


class ModelSpecTests(unittest.TestCase):
    def test_paths_expand_home(self):
        spec = registry.ModelSpec.from_dict({
            "id": "m", "path": "~/models/m.gguf", "mmproj": "~/models/mm.gguf",
            "lora": {"path": "~/loras/l.gguf", "scale": 0},
        })
        home = os.path.expanduser("~")
        self.assertEqual(spec.path, os.path.join(home, "models", "m.gguf"))
        self.assertEqual(spec.mmproj, os.path.join(home, "models", "mm.gguf"))
        self.assertEqual(spec.lora["path"], os.path.join(home, "loras", "l.gguf"))

    def test_mlock_sanitized_for_switchable_models(self):
        for bad_mode in ("mlock", "mmap+mlock", "MLOCK"):
            with self.subTest(bad_mode=bad_mode):
                with self.assertLogs("shiel.runtime.registry", level="WARNING"):
                    spec = registry.ModelSpec(id="qwen3-8b", load_mode=bad_mode, pinned=False)
                self.assertEqual(spec.load_mode, "mmap")
                self.assertTrue(any("mlock" in w for w in spec.warnings))

    def test_mlock_allowed_when_pinned(self):
        spec = registry.ModelSpec(id="tiny-helper", load_mode="mlock", pinned=True)
        self.assertEqual(spec.load_mode, "mlock")

    def test_slot_save_forced_false_for_hybrid_ssm_or_non_llama(self):
        with self.assertLogs("shiel.runtime.registry", level="WARNING"):
            s1 = registry.ModelSpec(id="qwen4-35b-a3b", engine="llama", hybrid_ssm=True, slot_save=True)
        self.assertFalse(s1.slot_save)
        self.assertTrue(any("slot_save" in w for w in s1.warnings))

        with self.assertLogs("shiel.runtime.registry", level="WARNING"):
            s2 = registry.ModelSpec(id="qwen3-8b", engine="strata", hybrid_ssm=False, slot_save=True)
        self.assertFalse(s2.slot_save)

        s3 = registry.ModelSpec(id="qwen3-8b", engine="llama", hybrid_ssm=False, slot_save=True)
        self.assertTrue(s3.slot_save)

    def test_roundtrip_dict(self):
        spec = registry.ModelSpec(
            id="gemma3-27b",
            name="Gemma 3 27B",
            engine="llama",
            path="/models/gemma-3-27b.gguf",
            mmproj="/models/mmproj.gguf",
            ctx=32768,
            parallel=4,
            slot_save=True,
            est_vram_gb=18.5,
            est_total_gb=18.5,
        )
        d = spec.to_dict()
        reloaded = registry.ModelSpec.from_dict(d)
        self.assertEqual(reloaded.id, "gemma3-27b")
        self.assertEqual(reloaded.ctx, 32768)
        self.assertEqual(reloaded.parallel, 4)
        self.assertTrue(reloaded.vision)
        self.assertTrue(reloaded.slot_save)


class MemoryEstimationTests(unittest.TestCase):
    def test_estimate_from_synthetic_hybrid_gguf_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            gguf_path = os.path.join(tmp, "Qwen4-35B-A3B-Q4_K_M.gguf")
            # 1 GiB logical size via sparse seek or small test file + real GGUF metadata
            kv = [
                ("general.architecture", gh.T_STRING, "qwen4moe"),
                ("general.name", gh.T_STRING, "Qwen4-35B-A3B"),
                ("qwen4moe.block_count", gh.T_UINT32, 41),
                ("qwen4moe.embedding_length", gh.T_UINT32, 2048),
                ("qwen4moe.attention.head_count", gh.T_UINT32, 16),
                ("qwen4moe.attention.head_count_kv", gh.T_UINT32, 4),
                ("qwen4moe.ssm.state_size", gh.T_UINT32, 128),
                ("qwen4moe.full_attention_interval", gh.T_UINT32, 4),
            ]
            _write_synthetic_gguf(gguf_path, kv, pad_bytes=4 * 1024 * 1024)

            spec = registry.ModelSpec(
                id="custom-hybrid",
                name="Custom Hybrid",
                engine="llama",
                path=gguf_path,
                ctx=65536,
                parallel=2,
                slot_save=True,
            )
            with self.assertLogs("shiel.runtime.registry", level="WARNING"):
                registry.estimate_model_memory(spec)

            self.assertTrue(spec.hybrid_ssm)
            self.assertFalse(spec.slot_save)
            self.assertGreater(spec.est_total_gb, 1.0)
            self.assertEqual(spec.est_vram_gb, spec.est_total_gb)

    def test_estimate_from_catalog_match(self):
        spec = registry.ModelSpec(
            id="qwen4-35b-a3b",
            name="Qwen4 35B-A3B",
            engine="llama",
            ctx=65536,
            parallel=2,
            slot_save=True,
        )
        registry.estimate_model_memory(spec)
        self.assertTrue(spec.hybrid_ssm)
        self.assertTrue(spec.vision)
        self.assertFalse(spec.slot_save)
        self.assertGreater(spec.est_total_gb, 30.0)

        dense = registry.ModelSpec(id="qwen3-8b", engine="llama", ctx=32768, parallel=1, slot_save=True)
        registry.estimate_model_memory(dense)
        self.assertFalse(dense.hybrid_ssm)
        self.assertFalse(dense.vision)
        self.assertTrue(dense.slot_save)
        self.assertGreater(dense.est_total_gb, 4.0)

    def test_estimate_follows_kv_type_and_extra_args(self):
        def est(**kw):
            spec = registry.ModelSpec(id="qwen3-8b", engine="llama", ctx=32768, parallel=1, **kw)
            registry.estimate_model_memory(spec)
            return spec.est_total_gb
        default, f16 = est(), est(kv_type="f16")
        self.assertLess(default, f16)
        self.assertEqual(est(extra_args=["-ctk", "q8_0", "-ctv", "q8_0"]), default)
        self.assertEqual(est(extra_args=["-ctk", "f16", "--cache-type-v=f16"]), f16)
        self.assertEqual(est(kv_type="f16", extra_args=["-ctk", "q8_0", "-ctv", "q8_0"]), default)
        self.assertEqual(est(extra_args=["-ctk", "f16"]), f16)   # K only: V follows, never mixed
        self.assertEqual(est(extra_args=["-ctk", "f16", "-ctv", "q8_0"]), f16)   # mixed: K wins

    def test_mixed_extra_args_warn(self):
        self.assertTrue(any("-ctk/-ctv" in w for w in registry.ModelSpec(
            id="m", extra_args=["-ctk", "f16", "-ctv", "q8_0"]).warnings))
        self.assertFalse(any("-ctk/-ctv" in w for w in registry.ModelSpec(id="m", extra_args=["-ctk", "f16"]).warnings))

    def test_kv_type_validation_and_roundtrip(self):
        spec = registry.ModelSpec(id="m", kv_type=" F16 ")
        self.assertEqual(spec.kv_type, "f16")
        self.assertEqual(registry.ModelSpec.from_dict(spec.to_dict()).kv_type, "f16")
        self.assertNotIn("kv_type", registry.ModelSpec(id="m").to_dict())
        bad = registry.ModelSpec(id="m", kv_type="q3_k")
        self.assertEqual(bad.kv_type, "")
        self.assertTrue(any("kv_type" in w for w in bad.warnings))

    def test_explicit_estimates_preserved(self):
        spec = registry.ModelSpec(
            id="qwen3-8b",
            est_vram_gb=6.5,
            est_ram_gb=1.0,
            est_total_gb=7.5,
        )
        registry.estimate_model_memory(spec)
        self.assertEqual(spec.est_vram_gb, 6.5)
        self.assertEqual(spec.est_ram_gb, 1.0)
        self.assertEqual(spec.est_total_gb, 7.5)


class RegistryStoreTests(unittest.TestCase):
    def test_load_save_hot_reload_and_aliases(self):
        with tempfile.TemporaryDirectory() as tmp:
            models_path = os.path.join(tmp, "models.json")
            payload = {
                "models": {
                    "qwen4-35b-a3b": {
                        "name": "Qwen4 35B-A3B",
                        "engine": "llama",
                        "ctx": 65536,
                        "parallel": 2,
                        "vision": True,
                        "est_vram_gb": 24.0,
                        "est_total_gb": 24.0,
                    },
                    "qwen3-4b": {
                        "name": "Qwen3 4B",
                        "engine": "llama",
                        "ctx": 32768,
                        "parallel": 2,
                        "pinned": True,
                        "est_vram_gb": 3.2,
                        "est_total_gb": 3.2,
                    },
                },
                "aliases": {
                    "shiel:default": "qwen4-35b-a3b",
                    "shiel:fast": {"model": "qwen3-4b"},
                    "shiel:vision": "qwen4-35b-a3b",
                    "qwen4-35b-a3b-unfiltered": {
                        "model": "qwen4-35b-a3b",
                        "lora": [{"id": 0, "scale": 1.0}],
                    },
                },
                "policy": {"min_residency_s": 30, "max_wait_s": 90},
            }
            with open(models_path, "w", encoding="utf-8") as f:
                json.dump(payload, f)

            store = registry.RegistryStore(
                config_path=models_path,
                stack_path=os.path.join(tmp, "stack.json"),
                webui_path=os.path.join(tmp, "webui.json"),
                api_proxy_path=os.path.join(tmp, "api-proxy.json"),
            )
            self.assertEqual(len(store.list_models()), 2)
            self.assertEqual(store.default_model_id(), "qwen4-35b-a3b")
            self.assertEqual(store.fast_model_id(), "qwen3-4b")
            self.assertEqual(store.vision_model_id(), "qwen4-35b-a3b")
            self.assertEqual(store.policy()["min_residency_s"], 30)
            self.assertEqual(store.policy()["sleep_idle_s"], 300)

            spec, lora, resolved_id = store.resolve("qwen4-35b-a3b-unfiltered")
            self.assertIsNotNone(spec)
            self.assertEqual(resolved_id, "qwen4-35b-a3b")
            self.assertEqual(lora, [{"id": 0, "scale": 1.0}])

            listing = store.openai_models_list(status_map={"qwen4-35b-a3b": "loaded"})
            self.assertEqual(listing["object"], "list")
            by_id = {item["id"]: item for item in listing["data"]}
            self.assertIn("qwen4-35b-a3b", by_id)
            self.assertIn("shiel:fast", by_id)
            self.assertIn("qwen4-35b-a3b-unfiltered", by_id)
            self.assertEqual(by_id["qwen4-35b-a3b"]["shiel"]["status"], "loaded")
            self.assertEqual(by_id["shiel:fast"]["shiel"]["alias_for"], "qwen3-4b")

            # Hot-reload on mtime change
            payload["models"]["qwen3-8b"] = {"name": "Qwen3 8B", "est_vram_gb": 6.0, "est_total_gb": 6.0}
            # Ensure distinct mtime_ns / size
            with open(models_path, "w", encoding="utf-8") as f:
                json.dump(payload, f)
            st = os.stat(models_path)
            os.utime(models_path, ns=(st.st_atime_ns, st.st_mtime_ns + 1_000_000_000))

            self.assertIsNotNone(store.get_model("qwen3-8b"))
            self.assertEqual(len(store.list_models()), 3)

            # Save atomic round-trip
            payload["policy"]["max_wait_s"] = 120
            store.save(payload)
            self.assertEqual(store.policy()["max_wait_s"], 120)

    def test_fallback_synthesis_external_and_api_proxy_aliases(self):
        with tempfile.TemporaryDirectory() as tmp:
            models_path = os.path.join(tmp, "models.json")
            stack_path = os.path.join(tmp, "stack.json")
            webui_path = os.path.join(tmp, "webui.json")
            proxy_path = os.path.join(tmp, "api-proxy.json")

            with open(stack_path, "w", encoding="utf-8") as f:
                json.dump({
                    "backend": "external",
                    "model_id": "qwen4-35b-a3b",
                    "model_name": "Qwen4 35B",
                    "upstream": "http://127.0.0.1:8080",
                }, f)
            with open(webui_path, "w", encoding="utf-8") as f:
                json.dump({"upstream": "http://127.0.0.1:8080", "model_id": "qwen4-35b-a3b"}, f)
            with open(proxy_path, "w", encoding="utf-8") as f:
                json.dump({
                    "upstream": "http://127.0.0.1:8080",
                    "models": {
                        "qwen4-35b-a3b": {"lora": [{"id": 0, "scale": 0.0}]},
                        "qwen4-35b-a3b-unfiltered": {
                            "model": "qwen4-35b-a3b",
                            "lora": [{"id": 0, "scale": 1.0}],
                        },
                    },
                }, f)

            store = registry.RegistryStore(
                config_path=models_path,
                stack_path=stack_path,
                webui_path=webui_path,
                api_proxy_path=proxy_path,
            )
            models = store.list_models()
            self.assertEqual(len(models), 1)
            self.assertEqual(models[0].id, "qwen4-35b-a3b")
            self.assertEqual(models[0].engine, "external")
            self.assertEqual(models[0].upstream_url, "http://127.0.0.1:8080")
            # Someone else's server holds the weights: Shiel allocates nothing for it.
            self.assertEqual((models[0].est_vram_gb, models[0].est_ram_gb, models[0].est_total_gb), (0.0, 0.0, 0.0))

            spec, lora, resolved_id = store.resolve("qwen4-35b-a3b-unfiltered")
            self.assertIsNotNone(spec)
            self.assertEqual(resolved_id, "qwen4-35b-a3b")
            self.assertEqual(lora, [{"id": 0, "scale": 1.0}])

    def test_fallback_synthesis_managed_llama_ctx_conversion(self):
        with tempfile.TemporaryDirectory() as tmp:
            stack_path = os.path.join(tmp, "stack.json")
            with open(stack_path, "w", encoding="utf-8") as f:
                json.dump({
                    "backend": "managed",
                    "model_id": "qwen3-8b",
                    "model_path": "/tmp/nonexistent-qwen3-8b.gguf",
                    "llama_run": {"ctx": 131072, "parallel": 2},
                }, f)

            store = registry.RegistryStore(
                config_path=os.path.join(tmp, "models.json"),
                stack_path=stack_path,
                webui_path=os.path.join(tmp, "webui.json"),
                api_proxy_path=os.path.join(tmp, "api-proxy.json"),
            )
            spec = store.get_model("qwen3-8b")
            self.assertIsNotNone(spec)
            self.assertEqual(spec.engine, "llama")
            self.assertEqual(spec.ctx, 65536)
            self.assertEqual(spec.parallel, 2)


class QualityAliasAndThinkingTests(unittest.TestCase):
    def _store(self, tmp, aliases):
        path = os.path.join(tmp, "models.json")
        with open(path, "w", encoding="utf-8") as f:
            json.dump({"models": {
                "main": {"name": "Main", "est_total_gb": 8.0},
                "big": {"name": "Big", "est_total_gb": 30.0},
                "gemma": {"name": "Gemma", "thinking": False},
            }, "aliases": aliases}, f)
        return registry.RegistryStore(config_path=path, stack_path=os.path.join(tmp, "stack.json"),
                                      webui_path=os.path.join(tmp, "webui.json"),
                                      api_proxy_path=os.path.join(tmp, "api-proxy.json"))

    def test_quality_alias_set(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = self._store(tmp, {"shiel:default": "main", "shiel:quality": "big"})
            self.assertEqual(store.quality_model_id(), "big")
            spec, _, rid = store.resolve("shiel:quality")
            self.assertEqual((spec.id, rid), ("big", "big"))

    def test_quality_alias_unset_or_missing_model(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = self._store(tmp, {"shiel:default": "main"})
            self.assertIsNone(store.quality_model_id())
            self.assertEqual(store.resolve("shiel:quality")[0].id, "main")
        with tempfile.TemporaryDirectory() as tmp:
            store = self._store(tmp, {"shiel:default": "main", "shiel:quality": "gone"})
            self.assertIsNone(store.quality_model_id())

    def test_thinking_flag(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = self._store(tmp, {})
            self.assertTrue(store.get_model("main").thinking)
            self.assertFalse(store.get_model("gemma").thinking)
            self.assertFalse(registry.model_thinks(store.get_model("gemma")))
            self.assertTrue(registry.model_thinks(store.get_model("main"), catalog={"chat_models": []}))

    def test_model_thinks_from_catalog(self):
        cat = {"chat_models": [{"id": "gemma3-27b", "name": "Gemma 3 27B", "thinking": False},
                               {"id": "qwen3-8b", "name": "Qwen3 8B"}]}
        self.assertFalse(registry.model_thinks("gemma3-27b", catalog=cat))
        self.assertFalse(registry.model_thinks("x", path="/m/gemma-3-27b-it-Q4_K_M.gguf", catalog=cat))
        self.assertTrue(registry.model_thinks("qwen3-8b", catalog=cat))
        self.assertTrue(registry.model_thinks("my-custom-model", catalog=cat))
        self.assertTrue(registry.model_thinks("", catalog=cat))


class DiscoverLocalModelsTests(unittest.TestCase):
    def test_groups_multipart_shards_and_attaches_mmproj(self):
        with tempfile.TemporaryDirectory() as tmp:
            model_dir = os.path.join(tmp, "Qwen4-35B")
            os.makedirs(model_dir)
            s1 = os.path.join(model_dir, "Qwen4-35B-A3B-Q4_K_M-00001-of-00002.gguf")
            s2 = os.path.join(model_dir, "Qwen4-35B-A3B-Q4_K_M-00002-of-00002.gguf")
            mm = os.path.join(model_dir, "mmproj-Qwen4-35B-f16.gguf")

            _write_synthetic_gguf(s1, [
                ("general.architecture", gh.T_STRING, "qwen4moe"),
                ("qwen4moe.block_count", gh.T_UINT32, 41),
                ("qwen4moe.embedding_length", gh.T_UINT32, 2048),
                ("qwen4moe.attention.head_count", gh.T_UINT32, 16),
                ("qwen4moe.attention.head_count_kv", gh.T_UINT32, 4),
            ], pad_bytes=2 * 1024 * 1024)
            with open(s2, "wb") as f:
                f.write(b"\x00" * (2 * 1024 * 1024))
            with open(mm, "wb") as f:
                f.write(b"\x00" * (512 * 1024))

            with mock.patch("hwprobe.scan_local_gguf", return_value=[]), \
                 mock.patch("os.path.expanduser", side_effect=lambda p: p.replace("~", tmp, 1) if p.startswith("~") else p):
                specs = registry.discover_local_models(extra_dirs=[tmp])

            # Only one model spec (shards grouped, mmproj NOT listed standalone)
            self.assertEqual(len(specs), 1)
            spec = specs[0]
            self.assertEqual(os.path.realpath(spec.path), os.path.realpath(s1))
            self.assertEqual(os.path.realpath(spec.mmproj), os.path.realpath(mm))
            self.assertTrue(spec.vision)
            self.assertTrue(spec.hybrid_ssm)

    def test_discover_from_probe_without_disk_scan(self):
        probe = {
            "localGguf": [
                {
                    "path": "/fake/dir/model-00002-of-00002.gguf",
                    "file": "model-00002-of-00002.gguf",
                    "name": "model",
                    "sizeBytes": 4 * (1024 ** 3),
                    "source": "hf",
                    "repo": "org/model-GGUF",
                    "isMmproj": False,
                },
                {
                    "path": "/fake/dir/model-00001-of-00002.gguf",
                    "file": "model-00001-of-00002.gguf",
                    "name": "model",
                    "sizeBytes": 6 * (1024 ** 3),
                    "source": "hf",
                    "repo": "org/model-GGUF",
                    "isMmproj": False,
                },
                {
                    "path": "/fake/dir/mmproj-f16.gguf",
                    "file": "mmproj-f16.gguf",
                    "name": "mmproj-f16",
                    "sizeBytes": 1 * (1024 ** 3),
                    "source": "hf",
                    "repo": "org/model-GGUF",
                    "isMmproj": True,
                },
            ]
        }
        with tempfile.TemporaryDirectory() as empty_home:
            with mock.patch("os.path.expanduser", side_effect=lambda p: p.replace("~", empty_home, 1) if p.startswith("~") else p):
                specs = registry.discover_local_models(probe=probe, extra_dirs=[])
        self.assertEqual(len(specs), 1)
        self.assertEqual(specs[0].path, os.path.abspath("/fake/dir/model-00001-of-00002.gguf"))
        self.assertEqual(specs[0].mmproj, os.path.abspath("/fake/dir/mmproj-f16.gguf"))
        self.assertTrue(specs[0].vision)
        self.assertGreater(specs[0].est_total_gb, 10.0)


class UnfilteredNameTests(unittest.TestCase):
    """"<model>-unfiltered" resolves for any configured model with LoRA adapters (Code's Unfiltered switch)."""

    def _store(self, tmp, aliases=None):
        path = os.path.join(tmp, "models.json")
        lora = {"adapters": [{"id": "a", "path": "/x/a.gguf"}], "active": "a"}
        with open(path, "w", encoding="utf-8") as f:
            json.dump({"models": {"m-lora": {"name": "M", "engine": "llama", "lora": lora},
                                  "m-plain": {"name": "P", "engine": "llama"}},
                       "aliases": aliases or {}}, f)
        return registry.RegistryStore(config_path=path, stack_path=os.path.join(tmp, "stack.json"),
                                      webui_path=os.path.join(tmp, "webui.json"),
                                      api_proxy_path=os.path.join(tmp, "api-proxy.json"))

    def test_resolves_for_models_with_adapters_only(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = self._store(tmp)
            spec, lora, rid = store.resolve("m-lora-unfiltered")
            self.assertEqual((spec.id, rid, lora), ("m-lora", "m-lora", [{"id": 0, "scale": 1.0}]))
            spec, lora, rid = store.resolve("m-plain-unfiltered")
            self.assertIsNone(spec)
            self.assertIsNone(lora)
            self.assertEqual(store.lora_model_ids(), ["m-lora"])

    def test_explicit_alias_wins(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = self._store(tmp, {"m-lora-unfiltered": {"model": "m-lora", "lora": [{"id": 0, "scale": 0.5}]}})
            self.assertEqual(store.resolve("m-lora-unfiltered")[1], [{"id": 0, "scale": 0.5}])


if __name__ == "__main__":
    unittest.main()
