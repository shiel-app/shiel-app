import json
import os
import tempfile
import threading
import time
import unittest

from shiel.runtime import broker as broker_mod  # noqa: E402
from shiel.runtime import (
    BrokerError,
    GpuLease,
    LeaseTimeoutError,
    MemoryLimitError,
    MemorySnapshot,
    ModelBroker,
    ModelNotFoundError,
    ModelRuntimeState,
    ModelSpec,
    RegistryStore,
    SlotCacheManager,
    TurnLease,
)


class _FakeClock:
    """Thread-safe controllable monotonic clock for deterministic scheduler tests."""

    def __init__(self, initial: float = 100.0) -> None:
        self._lock = threading.Lock()
        self._now = float(initial)

    def __call__(self) -> float:
        with self._lock:
            return self._now

    def advance(self, delta: float) -> float:
        with self._lock:
            self._now += float(delta)
            return self._now


class _FakeWorker:
    """Thread-safe fake EngineWorker recording lifecycle events and simulating load/sleep."""

    def __init__(self, *, supports_checkpoint: bool = False, load_delay_s: float = 0.0) -> None:
        self._lock = threading.RLock()
        self.supports_checkpoint = supports_checkpoint
        self.load_delay_s = float(load_delay_s)
        self.loaded: dict[str, str] = {}
        self.sleeping: set[str] = set()
        self.events: list[tuple[str, str, str]] = []
        self.load_gate: threading.Event | None = None
        self.fail_load_models: set[str] = set()
        self.stopped = False

    def load_model(self, spec, timeout_s: float = 120.0) -> str:
        mid = spec.id
        gate = self.load_gate
        if gate is not None:
            gate.wait(timeout=2.0)
        if self.load_delay_s > 0:
            time.sleep(self.load_delay_s)
        with self._lock:
            if mid in self.fail_load_models:
                raise RuntimeError(f"synthetic load failure for {mid}")
            url = f"http://127.0.0.1:18000/{mid}"
            self.loaded[mid] = url
            self.sleeping.discard(mid)
            self.events.append(("load", mid, ""))
            return url

    def unload_model(self, model_id: str, timeout_s: float = 30.0) -> bool:
        with self._lock:
            self.loaded.pop(model_id, None)
            self.sleeping.discard(model_id)
            self.events.append(("unload", model_id, ""))
            return True

    def sleep_model(self, model_id: str) -> bool:
        with self._lock:
            self.loaded.pop(model_id, None)
            if self.supports_checkpoint:
                self.sleeping.add(model_id)
                self.events.append(("sleep", model_id, "checkpoint"))
                return True
            self.events.append(("sleep", model_id, "unload"))
            return True

    def wake_model(self, model_id: str, spec=None, timeout_s: float = 120.0) -> str:
        with self._lock:
            if model_id in self.sleeping:
                self.sleeping.discard(model_id)
                url = f"http://127.0.0.1:18000/{model_id}"
                self.loaded[model_id] = url
                self.events.append(("wake", model_id, ""))
                return url
        return self.load_model(spec, timeout_s=timeout_s)

    def save_slot(self, model_id: str, slot_id: int, filename: str) -> bool:
        with self._lock:
            self.events.append(("save_slot", model_id, filename))
            return True

    def restore_slot(self, model_id: str, slot_id: int, filename: str) -> bool:
        with self._lock:
            self.events.append(("restore_slot", model_id, filename))
            return True

    def health(self, model_id: str | None = None) -> bool:
        with self._lock:
            if model_id is None:
                return bool(self.loaded)
            return model_id in self.loaded

    def endpoint_url(self, model_id: str) -> str | None:
        with self._lock:
            return self.loaded.get(model_id)

    def pid(self, model_id: str) -> int | None:
        with self._lock:
            if model_id in self.loaded or model_id in self.sleeping:
                return 4242
            return None

    def stop_all(self) -> None:
        with self._lock:
            self.loaded.clear()
            self.sleeping.clear()
            self.stopped = True


def _write_registry(tmp_dir: str, models: list[dict], policy: dict | None = None, aliases: dict | None = None) -> RegistryStore:
    cfg_path = os.path.join(tmp_dir, "models.json")
    payload = {
        "models": models,
        "aliases": aliases or {},
        "policy": policy or {},
    }
    with open(cfg_path, "w", encoding="utf-8") as f:
        json.dump(payload, f)
    return RegistryStore(config_path=cfg_path)


def _mac_64gb_snapshot(*, wired_gb: float = 4.0) -> MemorySnapshot:
    # Unified Mac 64 GB, metal budget 46 GB (0.85 * 46 = 39.1 -> wait: 56 GB budget for 40+4=44 GB test!)
    return MemorySnapshot(
        platform="mac",
        unified=True,
        total_ram_gb=64.0,
        used_ram_gb=12.0,
        avail_ram_gb=50.0,
        cached_gb=4.0,
        wired_gb=wired_gb,
        vram_total_gb=56.0,
        vram_used_gb=wired_gb,
        vram_free_gb=56.0 - wired_gb,
        metal_budget_gb=56.0,
        pressure="ok",
    )


def _gpu_24gb_snapshot(*, vram_used_gb: float = 0.5) -> MemorySnapshot:
    return MemorySnapshot(
        platform="linux",
        unified=False,
        total_ram_gb=64.0,
        used_ram_gb=8.0,
        avail_ram_gb=56.0,
        vram_total_gb=24.0,
        vram_used_gb=vram_used_gb,
        vram_free_gb=max(0.0, 24.0 - vram_used_gb),
        pressure="ok",
    )


class TestModelBroker(unittest.TestCase):
    def test_non_preemption_invariant(self):
        """Model A with active_turns=1 is NEVER unloaded until Turn A finishes, then Model B loads."""
        with tempfile.TemporaryDirectory() as tmp:
            reg = _write_registry(
                tmp,
                models=[
                    {"id": "model-a", "engine": "llama", "est_vram_gb": 16.0, "est_total_gb": 16.0},
                    {"id": "model-b", "engine": "llama", "est_vram_gb": 16.0, "est_total_gb": 16.0},
                ],
                policy={"min_residency_s": 0.0, "max_wait_s": 0.0, "max_batch_window_s": 0.0},
            )
            worker = _FakeWorker()
            broker = ModelBroker(
                reg,
                worker_factory=lambda _spec: worker,
                snapshot_fn=lambda: _gpu_24gb_snapshot(),
            )
            try:
                turn_a = broker.acquire_turn("model-a")
                self.assertEqual(broker.status()["models"][0]["active_turns"], 1)

                b_started = threading.Event()
                b_done = threading.Event()
                b_result: list[TurnLease] = []
                b_errors: list[Exception] = []

                def run_b():
                    b_started.set()
                    try:
                        with broker.acquire_turn("model-b", timeout_s=5.0) as lease:
                            b_result.append(lease)
                    except Exception as exc:
                        b_errors.append(exc)
                    finally:
                        b_done.set()

                t_b = threading.Thread(target=run_b)
                t_b.start()
                self.assertTrue(b_started.wait(timeout=1.0))
                # Give B a moment to enter the wait loop against active Turn A.
                time.sleep(0.03)
                self.assertFalse(b_done.is_set(), "Model B must wait while Model A has active_turns=1")
                self.assertIn("model-a", worker.loaded)
                self.assertNotIn("model-b", worker.loaded)

                # Release Turn A -> Model A can now be evicted and Model B loads.
                turn_a.release()
                # Idempotent second release must be safe.
                turn_a.release()

                self.assertTrue(b_done.wait(timeout=2.0))
                t_b.join(timeout=1.0)
                self.assertEqual(b_errors, [])
                self.assertEqual(len(b_result), 1)
                self.assertEqual(b_result[0].model_id, "model-b")
                self.assertNotIn("model-a", worker.loaded)
                self.assertIn("model-b", worker.loaded)
            finally:
                broker.shutdown()

    def test_co_residency_packing_zero_evictions(self):
        """Large Model A (40 GB) + small pinned Model S (4 GB) remain loaded together on 64 GB Mac."""
        with tempfile.TemporaryDirectory() as tmp:
            reg = _write_registry(
                tmp,
                models=[
                    {"id": "qwen4-35b", "engine": "llama", "est_vram_gb": 40.0, "est_total_gb": 40.0},
                    {"id": "qwen3-4b", "engine": "llama", "est_vram_gb": 4.0, "est_total_gb": 4.0, "pinned": True},
                ],
            )
            worker = _FakeWorker()
            broker = ModelBroker(
                reg,
                worker_factory=lambda _spec: worker,
                snapshot_fn=lambda: _mac_64gb_snapshot(wired_gb=2.0),
            )
            try:
                with broker.acquire_turn("qwen4-35b") as lease_a:
                    self.assertEqual(lease_a.model_id, "qwen4-35b")
                    with broker.acquire_turn("qwen3-4b") as lease_s:
                        self.assertEqual(lease_s.model_id, "qwen3-4b")

                st = broker.status()
                by_id = {m["model_id"]: m for m in st["models"]}
                self.assertEqual(by_id["qwen4-35b"]["state"], "loaded")
                self.assertEqual(by_id["qwen3-4b"]["state"], "loaded")
                self.assertEqual(st["stats"]["swaps"], 0)
                self.assertEqual(by_id["qwen4-35b"]["evict_count"], 0)
                self.assertEqual(by_id["qwen3-4b"]["evict_count"], 0)
            finally:
                broker.shutdown()

    def test_anti_thrashing_hysteresis_and_no_starvation(self):
        """With min_residency_s=0.3 and max_wait_s=0.6, A batches during residency and B never starves."""
        with tempfile.TemporaryDirectory() as tmp:
            reg = _write_registry(
                tmp,
                models=[
                    {"id": "model-a", "engine": "llama", "est_vram_gb": 16.0, "est_total_gb": 16.0},
                    {"id": "model-b", "engine": "llama", "est_vram_gb": 16.0, "est_total_gb": 16.0},
                ],
                policy={
                    "min_residency_s": 0.3,
                    "max_wait_s": 0.6,
                    "max_batch_window_s": 0.6,
                },
            )
            clock = _FakeClock(1000.0)
            worker = _FakeWorker()
            broker = ModelBroker(
                reg,
                worker_factory=lambda _spec: worker,
                snapshot_fn=lambda: _gpu_24gb_snapshot(),
                clock_fn=clock,
            )
            try:
                order: list[str] = []
                # t=0.0: Turn A1 acquires Model A.
                a1 = broker.acquire_turn("model-a")
                order.append("a1_acquired")

                # t=0.05: Waiter B starts waiting behind active Turn A1.
                clock.advance(0.05)
                b_acquired = threading.Event()
                b_errors: list[Exception] = []

                def run_b():
                    try:
                        with broker.acquire_turn("model-b", timeout_s=5.0):
                            order.append("b_acquired")
                            b_acquired.set()
                    except Exception as exc:
                        b_errors.append(exc)

                t_b = threading.Thread(target=run_b)
                t_b.start()
                time.sleep(0.02)

                # t=0.10 (< min_residency_s=0.3 and < max_wait_s=0.6): Turn A2 MUST batch-admit!
                clock.advance(0.05)
                a2 = broker.acquire_turn("model-a", timeout_s=0.5)
                order.append("a2_acquired")
                self.assertFalse(b_acquired.is_set())

                # Advance clock past max_wait_s (t = +0.65 > 0.6): A MUST enter draining so B won't starve.
                clock.advance(0.65)
                with broker._lock:
                    broker._cond.notify_all()

                # Turn A3 arriving after max_wait_s MUST queue behind B rather than extending A!
                a3_done = threading.Event()
                a3_errors: list[Exception] = []

                def run_a3():
                    try:
                        with broker.acquire_turn("model-a", timeout_s=5.0):
                            order.append("a3_acquired")
                            a3_done.set()
                    except Exception as exc:
                        a3_errors.append(exc)

                t_a3 = threading.Thread(target=run_a3)
                t_a3.start()
                time.sleep(0.02)
                self.assertFalse(a3_done.is_set(), "Turn A3 must queue behind starved Model B")

                # Release batched A1 and A2 -> B runs before A3!
                a1.release()
                a2.release()
                self.assertTrue(b_acquired.wait(timeout=2.0))
                self.assertTrue(a3_done.wait(timeout=2.0))
                t_b.join(timeout=1.0)
                t_a3.join(timeout=1.0)

                self.assertEqual(b_errors, [])
                self.assertEqual(a3_errors, [])
                self.assertEqual(order, ["a1_acquired", "a2_acquired", "b_acquired", "a3_acquired"])
            finally:
                broker.shutdown()

    def test_sse_keepalive_and_waiter_cancellation(self):
        """on_wait fires while waiting for a swap, and cancel_event aborts cleanly without leaking."""
        with tempfile.TemporaryDirectory() as tmp:
            reg = _write_registry(
                tmp,
                models=[
                    {"id": "model-a", "engine": "llama", "est_vram_gb": 16.0, "est_total_gb": 16.0},
                    {"id": "model-b", "engine": "llama", "est_vram_gb": 16.0, "est_total_gb": 16.0},
                ],
                policy={
                    "min_residency_s": 0.0,
                    "max_wait_s": 0.0,
                    "max_batch_window_s": 0.0,
                    "keepalive_s": 0.02,
                },
            )
            worker = _FakeWorker()
            broker = ModelBroker(
                reg,
                worker_factory=lambda _spec: worker,
                snapshot_fn=lambda: _gpu_24gb_snapshot(),
            )
            try:
                a_turn = broker.acquire_turn("model-a")
                wait_msgs: list[str] = []
                cancel_ev = threading.Event()
                b1_exc: list[Exception] = []

                def run_b1():
                    try:
                        broker.acquire_turn(
                            "model-b",
                            timeout_s=5.0,
                            on_wait=wait_msgs.append,
                            cancel_event=cancel_ev,
                        )
                    except Exception as exc:
                        b1_exc.append(exc)

                t_b1 = threading.Thread(target=run_b1)
                t_b1.start()

                # Wait until at least one keepalive callback fires.
                deadline = time.monotonic() + 1.0
                while len(wait_msgs) < 1 and time.monotonic() < deadline:
                    time.sleep(0.01)
                self.assertGreaterEqual(len(wait_msgs), 1)
                self.assertTrue(any("model-b" in m for m in wait_msgs))

                # Cancel waiter B1 while Model A is still busy.
                cancel_ev.set()
                t_b1.join(timeout=1.0)
                self.assertEqual(len(b1_exc), 1)
                self.assertIsInstance(b1_exc[0], LeaseTimeoutError)

                # active_turns on Model A must remain 1 (uncorrupted) and B2 must still succeed.
                st_before = {m["model_id"]: m for m in broker.status()["models"]}
                self.assertEqual(st_before["model-a"]["active_turns"], 1)
                self.assertEqual(broker.status()["queued_turns"], 0)

                b2_done = threading.Event()
                b2_err: list[Exception] = []

                def run_b2():
                    try:
                        with broker.acquire_turn("model-b", timeout_s=5.0):
                            b2_done.set()
                    except Exception as exc:
                        b2_err.append(exc)

                t_b2 = threading.Thread(target=run_b2)
                t_b2.start()
                a_turn.release()
                self.assertTrue(b2_done.wait(timeout=2.0))
                t_b2.join(timeout=1.0)
                self.assertEqual(b2_err, [])

                st_after = {m["model_id"]: m for m in broker.status()["models"]}
                self.assertEqual(st_after["model-a"]["active_turns"], 0)
                self.assertEqual(st_after["model-b"]["active_turns"], 0)
            finally:
                broker.shutdown()

    def test_kv_slot_save_restore_gating_full_vs_hybrid_ssm(self):
        """Full-attention slot_save=True saves/restores KV slots; hybrid_ssm=True NEVER does."""
        with tempfile.TemporaryDirectory() as tmp:
            slot_dir = os.path.join(tmp, "slots")
            reg = _write_registry(
                tmp,
                models=[
                    {
                        "id": "attn-model",
                        "engine": "llama",
                        "est_vram_gb": 16.0,
                        "est_total_gb": 16.0,
                        "hybrid_ssm": False,
                        "slot_save": True,
                    },
                    {
                        "id": "qwen4-ssm",
                        "engine": "llama",
                        "est_vram_gb": 16.0,
                        "est_total_gb": 16.0,
                        "hybrid_ssm": True,
                        "slot_save": True,  # Registry forces False; broker also enforces!
                    },
                ],
                policy={"min_residency_s": 0.0, "max_wait_s": 0.0, "max_batch_window_s": 0.0},
            )
            worker = _FakeWorker()
            broker = ModelBroker(
                reg,
                worker_factory=lambda _spec: worker,
                snapshot_fn=lambda: _gpu_24gb_snapshot(),
                slot_save_dir=slot_dir,
            )
            try:
                # 1. Run full-attention model with chat_key="conv-42".
                with broker.acquire_turn("attn-model", chat_key="conv-42") as l1:
                    self.assertFalse(l1.slot_restored)

                # 2. Switch to hybrid_ssm model -> evicts attn-model (must save slot!).
                with broker.acquire_turn("qwen4-ssm", chat_key="conv-42") as l2:
                    self.assertFalse(l2.slot_restored)

                # Verify save_slot was called for attn-model.
                attn_saves = [e for e in worker.events if e[0] == "save_slot" and e[1] == "attn-model"]
                self.assertEqual(len(attn_saves), 1)

                # 3. Even if someone mutates spec.slot_save=True on hybrid_ssm, broker NEVER saves/restores it.
                ssm_spec = reg.get_model("qwen4-ssm")
                ssm_spec.slot_save = True

                # Switch back to attn-model with same chat_key -> evicts qwen4-ssm, restores attn-model slot!
                with broker.acquire_turn("attn-model", chat_key="conv-42") as l3:
                    self.assertTrue(l3.slot_restored)

                ssm_slot_ops = [
                    e for e in worker.events if e[1] == "qwen4-ssm" and e[0] in ("save_slot", "restore_slot")
                ]
                self.assertEqual(ssm_slot_ops, [])
                attn_restores = [e for e in worker.events if e[0] == "restore_slot" and e[1] == "attn-model"]
                self.assertEqual(len(attn_restores), 1)

                stats = broker.status()["stats"]
                self.assertEqual(stats["slot_saves"], 1)
                self.assertEqual(stats["slot_restores"], 1)
            finally:
                broker.shutdown()

    def test_gpu_lease_coresident_vs_exclusive_yield_and_reclaim(self):
        """Covers co-resident Draw Things, contended ComfyUI idle-warm + auto-reclaim, and waiting LLM unblock."""
        # Case A: 64 GB Mac + Draw Things 2.0 GB -> co-resident (exclusive=False), LLM stays loaded!
        with tempfile.TemporaryDirectory() as tmp_mac:
            reg_mac = _write_registry(
                tmp_mac,
                models=[{"id": "qwen-mac", "engine": "llama", "est_vram_gb": 30.0, "est_total_gb": 30.0}],
            )
            w_mac = _FakeWorker()
            b_mac = ModelBroker(
                reg_mac,
                worker_factory=lambda _spec: w_mac,
                snapshot_fn=lambda: _mac_64gb_snapshot(wired_gb=2.0),
            )
            try:
                b_mac.load_model("qwen-mac")
                with b_mac.acquire_gpu("draw-things", 2.0, engine="draw_things") as gpu_lease:
                    self.assertFalse(gpu_lease.exclusive)
                    self.assertEqual(gpu_lease.yielded_models, [])
                    self.assertIn("qwen-mac", w_mac.loaded)
                self.assertEqual(b_mac.status()["stats"]["gpu_yields"], 0)
            finally:
                b_mac.shutdown()

        # Case B & C: 24 GB GPU + LLM (18 GB) + ComfyUI (12.5 GB)
        with tempfile.TemporaryDirectory() as tmp_gpu:
            reg_gpu = _write_registry(
                tmp_gpu,
                models=[{"id": "qwen-24g", "engine": "llama", "est_vram_gb": 18.0, "est_total_gb": 18.0}],
                policy={"min_residency_s": 0.0, "max_wait_s": 0.0, "max_batch_window_s": 0.0},
            )
            w_gpu = _FakeWorker(supports_checkpoint=True)
            comfy_resident = {"flag": False}
            reclaim_calls: list[str] = []

            def snap_24g():
                used = 12.5 if comfy_resident["flag"] else 0.5
                return _gpu_24gb_snapshot(vram_used_gb=used)

            def reclaim_comfy():
                reclaim_calls.append("reclaimed")
                comfy_resident["flag"] = False

            b_gpu = ModelBroker(
                reg_gpu,
                worker_factory=lambda _spec: w_gpu,
                snapshot_fn=snap_24g,
            )
            try:
                # Start an active LLM turn.
                llm_turn = b_gpu.acquire_turn("qwen-24g")
                gpu_acquired = threading.Event()
                leases: list[GpuLease] = []

                def run_comfy():
                    lease = b_gpu.acquire_gpu("comfy-render-1", 12.5, engine="comfy")
                    comfy_resident["flag"] = True
                    leases.append(lease)
                    gpu_acquired.set()

                t_comfy = threading.Thread(target=run_comfy)
                t_comfy.start()
                time.sleep(0.03)
                self.assertFalse(gpu_acquired.is_set(), "ComfyUI must wait while LLM turn is active")

                # Drain LLM turn -> LLM sleeps, ComfyUI gets exclusive=True.
                llm_turn.release()
                self.assertTrue(gpu_acquired.wait(timeout=2.0))
                t_comfy.join(timeout=1.0)
                gpu_l = leases[0]
                self.assertTrue(gpu_l.exclusive)
                self.assertEqual(gpu_l.yielded_models, ["qwen-24g"])
                self.assertIn("qwen-24g", w_gpu.sleeping)

                # Release ComfyUI with still_resident=True while NO LLM waits -> stays warm!
                rel_res = gpu_l.release(still_resident=True, reclaim_cb=reclaim_comfy)
                self.assertEqual(rel_res, {"llm_waiting": False, "released": True})
                self.assertEqual(reclaim_calls, [])
                self.assertEqual(b_gpu.status()["reclaimable_gpu"], ["comfy"])

                # Now a new LLM turn arrives -> reclaim_cb fires automatically before LLM wakes/reloads!
                with b_gpu.acquire_turn("qwen-24g") as turn2:
                    self.assertEqual(len(reclaim_calls), 1)
                    self.assertFalse(comfy_resident["flag"])
                    self.assertEqual(turn2.model_id, "qwen-24g")

                # Case C: Contended release while an LLM turn IS waiting.
                gpu_l2 = b_gpu.acquire_gpu("comfy-render-2", 12.5, engine="comfy")
                comfy_resident["flag"] = True
                self.assertTrue(gpu_l2.exclusive)

                llm_unblocked = threading.Event()

                def run_waiting_llm():
                    with b_gpu.acquire_turn("qwen-24g", timeout_s=5.0):
                        llm_unblocked.set()

                t_llm = threading.Thread(target=run_waiting_llm)
                t_llm.start()
                time.sleep(0.03)
                self.assertFalse(llm_unblocked.is_set())

                rel_res2 = gpu_l2.release(still_resident=True, reclaim_cb=reclaim_comfy)
                self.assertEqual(rel_res2, {"llm_waiting": True, "released": True})
                self.assertEqual(len(reclaim_calls), 2)
                self.assertTrue(llm_unblocked.wait(timeout=2.0))
                t_llm.join(timeout=1.0)
            finally:
                b_gpu.shutdown()

    def test_status_introspection_and_counters(self):
        """Verify broker.status() schema and counters (swaps, gpu_yields, reclaims, slot_saves)."""
        with tempfile.TemporaryDirectory() as tmp:
            reg = _write_registry(
                tmp,
                models=[
                    {
                        "id": "m1",
                        "engine": "llama",
                        "est_vram_gb": 16.0,
                        "est_total_gb": 16.0,
                        "slot_save": True,
                    },
                    {
                        "id": "m2",
                        "engine": "llama",
                        "est_vram_gb": 16.0,
                        "est_total_gb": 16.0,
                    },
                ],
                aliases={"fast": "m1"},
                policy={"min_residency_s": 0.0, "max_wait_s": 0.0, "max_batch_window_s": 0.0},
            )
            worker = _FakeWorker()
            broker = ModelBroker(
                reg,
                worker_factory=lambda _spec: worker,
                snapshot_fn=lambda: _gpu_24gb_snapshot(),
                slot_save_dir=os.path.join(tmp, "slots"),
            )
            try:
                with broker.acquire_turn("fast", chat_key="c1"):
                    pass
                with broker.acquire_turn("m2"):
                    pass
                gpu = broker.acquire_gpu("comfy", 12.5, engine="comfy")
                gpu.release(still_resident=True, reclaim_cb=lambda: None)
                broker.reclaim_idle_gpu()

                st = broker.status()
                for key in (
                    "models",
                    "aliases",
                    "policy",
                    "memory",
                    "active_gpu_leases",
                    "reclaimable_gpu",
                    "queued_turns",
                    "stats",
                ):
                    self.assertIn(key, st)

                self.assertEqual(st["queued_turns"], 0)
                self.assertEqual(st["reclaimable_gpu"], [])
                self.assertEqual(st["stats"]["swaps"], 1)
                self.assertEqual(st["stats"]["gpu_yields"], 1)
                self.assertEqual(st["stats"]["reclaims"], 1)
                self.assertEqual(st["stats"]["slot_saves"], 1)
                self.assertIn("fast", st["aliases"])
                self.assertEqual(st["memory"]["vram_total_gb"], 24.0)
            finally:
                broker.shutdown()

    def test_slot_cache_lru_pruning_and_error_cases(self):
        """Verify SlotCacheManager LRU `.bin` pruning, ModelNotFoundError, and MemoryLimitError."""
        with tempfile.TemporaryDirectory() as tmp:
            slot_dir = os.path.join(tmp, "slots")
            os.makedirs(slot_dir, exist_ok=True)
            clock = _FakeClock(10.0)
            # Cap at ~150 bytes so adding three 100-byte slots prunes the oldest two.
            mgr = SlotCacheManager(
                slot_save_dir=slot_dir,
                max_slot_cache_gb=150.0 / (1024 ** 3),
                clock_fn=clock,
            )
            f1 = mgr.slot_filename("m1", "chat-1")
            f2 = mgr.slot_filename("m1", "chat-2")
            f3 = mgr.slot_filename("m1", "chat-3")
            for fn in (f1, f2, f3):
                with open(os.path.join(slot_dir, fn), "wb") as fh:
                    fh.write(b"x" * 100)

            mgr.record_save("m1", "chat-1", size_bytes=100)
            clock.advance(1.0)
            mgr.record_save("m1", "chat-2", size_bytes=100)
            clock.advance(1.0)
            mgr.record_save("m1", "chat-3", size_bytes=100)

            self.assertFalse(os.path.exists(os.path.join(slot_dir, f1)))
            self.assertFalse(os.path.exists(os.path.join(slot_dir, f2)))
            self.assertTrue(os.path.exists(os.path.join(slot_dir, f3)))

            reg = _write_registry(
                tmp,
                models=[{"id": "huge", "engine": "llama", "est_vram_gb": 99.0, "est_total_gb": 99.0}],
            )
            broker = ModelBroker(
                reg,
                worker_factory=lambda _spec: _FakeWorker(),
                snapshot_fn=lambda: _gpu_24gb_snapshot(),
            )
            try:
                with self.assertRaises(ModelNotFoundError):
                    broker.acquire_turn("does-not-exist")
                with self.assertRaises(MemoryLimitError):
                    broker.acquire_turn("huge")
            finally:
                broker.shutdown()

    def test_admin_drain_pinned_eviction_order_and_reaper(self):
        """Verify unload/sleep respect active turns, evict unpinned before pinned, and reaper skips pinned."""
        with tempfile.TemporaryDirectory() as tmp:
            reg = _write_registry(
                tmp,
                models=[
                    {"id": "pinned-small", "engine": "llama", "est_vram_gb": 4.0, "est_total_gb": 4.0, "pinned": True},
                    {"id": "unpinned-mid", "engine": "llama", "est_vram_gb": 10.0, "est_total_gb": 10.0},
                    {"id": "large-new", "engine": "llama", "est_vram_gb": 18.0, "est_total_gb": 18.0},
                ],
                policy={"min_residency_s": 0.0, "max_wait_s": 0.0, "max_batch_window_s": 0.0, "sleep_idle_s": 5.0},
            )
            clock = _FakeClock(100.0)
            worker = _FakeWorker(supports_checkpoint=True)
            broker = ModelBroker(
                reg,
                worker_factory=lambda _spec: worker,
                snapshot_fn=lambda: _gpu_24gb_snapshot(),
                clock_fn=clock,
            )
            try:
                broker.load_model("pinned-small")
                clock.advance(1.0)
                turn = broker.acquire_turn("unpinned-mid")

                # Admin unload while active_turns=1 with 0.01s drain timeout must refuse to preempt.
                self.assertFalse(broker.unload_model("unpinned-mid", wait_drain_s=0.01))
                self.assertIn("unpinned-mid", worker.loaded)
                turn.release()

                # Loading large-new (18 GB) on 24 GB GPU requires evicting unpinned-mid (10 GB) first,
                # leaving pinned-small (4 GB) co-resident (18 + 4 = 22 <= 23.0)!
                broker.load_model("large-new")
                self.assertIn("pinned-small", worker.loaded)
                self.assertIn("large-new", worker.loaded)
                self.assertNotIn("unpinned-mid", worker.loaded)

                # Advance past sleep_idle_s -> reaper sleeps unpinned large-new, leaves pinned-small loaded!
                clock.advance(6.0)
                reaped = broker.reap_idle_once()
                self.assertEqual(reaped, ["large-new"])
                self.assertIn("pinned-small", worker.loaded)
                self.assertIn("large-new", worker.sleeping)
            finally:
                broker.shutdown()

    def test_external_endpoint_is_admitted_when_its_server_already_fills_memory(self):
        """A llama-server run by launchd, with no models.json: Shiel loads nothing for it, so
        memory admission must not refuse its turns (every request was a 503)."""
        with tempfile.TemporaryDirectory() as tmp:
            proxy_path = os.path.join(tmp, "api-proxy.json")
            with open(proxy_path, "w", encoding="utf-8") as f:
                json.dump({"upstream": "http://127.0.0.1:8080",
                           "models": {"qwen4-35b-a3b": {"lora": [{"id": 0, "scale": 0.0}]}}}, f)
            store = RegistryStore(
                config_path=os.path.join(tmp, "models.json"),
                stack_path=os.path.join(tmp, "stack.json"),
                webui_path=os.path.join(tmp, "webui.json"),
                api_proxy_path=proxy_path,
            )
            broker = ModelBroker(store, snapshot_fn=lambda: _mac_64gb_snapshot(wired_gb=40.0))
            try:
                with broker.acquire_turn("qwen4-35b-a3b", timeout_s=5.0) as lease:
                    self.assertEqual(lease.endpoint_url, "http://127.0.0.1:8080")
            finally:
                broker.shutdown()

    def _two_model_broker(self, tmp, worker, snapshot_for, a_gb, b_gb):
        """A broker whose memory snapshot includes the loaded models, as a real one does."""
        reg = _write_registry(
            tmp,
            models=[
                {"id": "model-a", "engine": "llama", "est_vram_gb": a_gb, "est_total_gb": a_gb},
                {"id": "model-b", "engine": "llama", "est_vram_gb": b_gb, "est_total_gb": b_gb},
            ],
        )
        sizes = {"model-a": a_gb, "model-b": b_gb}
        return ModelBroker(
            reg,
            worker_factory=lambda _spec: worker,
            snapshot_fn=lambda: snapshot_for(sum(sizes[m] for m in list(worker.loaded))),
        )

    def test_loaded_model_already_in_the_snapshot_is_not_counted_twice(self):
        cases = {
            "discrete": (lambda used: _gpu_24gb_snapshot(vram_used_gb=0.5 + used), 12.0, 8.0),
            "unified": (lambda used: _mac_64gb_snapshot(wired_gb=4.0 + used), 30.0, 8.0),
        }
        for name, (snapshot_for, a_gb, b_gb) in cases.items():
            with self.subTest(name), tempfile.TemporaryDirectory() as tmp:
                worker = _FakeWorker()
                broker = self._two_model_broker(tmp, worker, snapshot_for, a_gb, b_gb)
                try:
                    broker.acquire_turn("model-a").release()
                    broker.acquire_turn("model-b", timeout_s=5.0).release()
                    self.assertEqual(set(worker.loaded), {"model-a", "model-b"})
                    self.assertEqual(broker.status()["stats"]["swaps"], 0)
                finally:
                    broker.shutdown()

    def test_image_job_that_fits_beside_a_measured_model_needs_no_yield(self):
        with tempfile.TemporaryDirectory() as tmp:
            worker = _FakeWorker()
            broker = self._two_model_broker(
                tmp, worker, lambda used: _gpu_24gb_snapshot(vram_used_gb=0.5 + used), 12.0, 8.0)
            try:
                broker.acquire_turn("model-a").release()
                with broker.acquire_gpu("imagegen", 8.0, timeout_s=5.0) as lease:
                    self.assertFalse(lease.exclusive)
                self.assertIn("model-a", worker.loaded)
            finally:
                broker.shutdown()

    def test_a_model_still_loading_keeps_its_memory_reserved(self):
        """It isn't in the snapshot yet: with 8 GB already used by another process, a second
        10 GB load must wait rather than start beside it."""
        with tempfile.TemporaryDirectory() as tmp:
            worker = _FakeWorker()
            worker.load_gate = threading.Event()
            broker = self._two_model_broker(
                tmp, worker, lambda used: _gpu_24gb_snapshot(vram_used_gb=8.0 + used), 10.0, 10.0)
            try:
                a = threading.Thread(target=lambda: broker.acquire_turn("model-a", timeout_s=5.0).release())
                a.start()
                time.sleep(0.05)
                with self.assertRaises(LeaseTimeoutError):
                    broker.acquire_turn("model-b", timeout_s=0.3)
                self.assertNotIn("model-b", worker.loaded)
            finally:
                worker.load_gate.set()
                a.join(timeout=3.0)
                broker.shutdown()


class TestEvictSettle(unittest.TestCase):
    def _broker(self, tmp, snaps, settle_s):
        reg = _write_registry(
            tmp,
            models=[
                {"id": "big-a", "engine": "llama", "est_vram_gb": 40.0, "est_total_gb": 40.0, "pinned": True},
                {"id": "big-b", "engine": "llama", "est_vram_gb": 30.0, "est_total_gb": 30.0},
            ],
            policy={"evict_settle_s": settle_s},
        )
        state = {"evicted": False}
        worker = _FakeWorker()
        orig_unload = worker.unload_model

        def unload(model_id, *a, **k):
            state["evicted"] = True
            return orig_unload(model_id, *a, **k)

        worker.unload_model = unload
        worker.sleep_model = lambda model_id: False

        def snapshot():
            if not state["evicted"]:
                return _mac_64gb_snapshot(wired_gb=44.0 if worker_loaded() else 2.0)
            return snaps.pop(0) if snaps else _mac_64gb_snapshot(wired_gb=2.0)

        def worker_loaded():
            return state.get("a_loaded", False)

        broker = ModelBroker(reg, worker_factory=lambda _spec: worker, snapshot_fn=snapshot)
        return broker, state

    def test_admin_load_waits_for_evicted_memory_to_come_back(self):
        with tempfile.TemporaryDirectory() as tmp:
            slow = [_mac_64gb_snapshot(wired_gb=44.0) for _ in range(3)]  # still wired just after exit
            broker, state = self._broker(tmp, slow, settle_s=5.0)
            try:
                broker.load_model("big-a")
                state["a_loaded"] = True
                res = broker.load_model("big-b", timeout_s=10.0)
                self.assertEqual(res["state"], "loaded")
                by_id = {m["model_id"]: m for m in broker.status()["models"]}
                self.assertEqual(by_id["big-a"]["state"], "unloaded")
            finally:
                broker.shutdown()

    def test_without_settle_time_a_slow_release_still_refuses(self):
        with tempfile.TemporaryDirectory() as tmp:
            slow = [_mac_64gb_snapshot(wired_gb=44.0) for _ in range(3)]
            broker, state = self._broker(tmp, slow, settle_s=0)
            try:
                broker.load_model("big-a")
                state["a_loaded"] = True
                with self.assertRaises(MemoryLimitError):
                    broker.load_model("big-b", timeout_s=10.0)
            finally:
                broker.shutdown()


class TestEnginePolicyKwargs(unittest.TestCase):
    def setUp(self):
        # no default master-key file: these tests cover only what the policy sets
        from unittest import mock
        p = mock.patch.object(broker_mod.os.path, "isfile", return_value=False)
        p.start()
        self.addCleanup(p.stop)

    def test_policy_engine_settings_become_worker_kwargs(self):
        kw = broker_mod._engine_kwargs_from_policy({
            "llama_bin": "~/llama/llama-server",
            "api_key_file": "/etc/key",
            "engine_log_dir": "/logs",
            "sleep_idle_s": 5,
        })
        self.assertEqual(kw, {
            "llama_bin": os.path.expanduser("~/llama/llama-server"),
            "api_key_file": "/etc/key",
            "log_dir": "/logs",
        })
        self.assertEqual(broker_mod._engine_kwargs_from_policy({"llama_bin": "  ", "engine_log_dir": None}), {})


    def test_cache_ram_policy_key(self):
        f = broker_mod._engine_kwargs_from_policy
        self.assertEqual(f({"cache_ram_mib": 1024}), {"cache_ram_mib": 1024})
        self.assertEqual(f({"cache_ram_mib": -1}), {"cache_ram_mib": -1})
        self.assertEqual(f({"cache_ram_mib": 0}), {"cache_ram_mib": 0})
        self.assertEqual(f({"cache_ram_mib": "2048"}), {"cache_ram_mib": 2048})
        for bad in (None, "", "  ", "lots", 1.5, True, [], {}):
            self.assertEqual(f({"cache_ram_mib": bad}), {}, bad)



if __name__ == "__main__":
    unittest.main()
