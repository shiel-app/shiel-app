"""Hermetic unit tests for multi-model selection, Broker routing, runtime endpoints,
fast-helper fallback, and internal image reclaim in server.py.
Run:  ./venv/bin/python -m unittest tests/test_server_multimodel.py -v
"""
import copy
import http.client
import json
import os
import shutil
import sys
import tempfile
import threading
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import hermetic  # noqa: E402,F401  (scratch config dir, never ~/.config/shiel)
import server  # noqa: E402
from shiel.chat import compaction, store  # noqa: E402
from shiel.mcp import connectors  # noqa: E402
from shiel.ops import telemetry as _telemetry  # noqa: E402
from shiel.runtime import registry  # noqa: E402
from test_tool_loop import FakeResp, sse, text_reply  # noqa: E402


class RecordingConn:
    """Fake HTTPConnection/HTTPSConnection that captures host, headers, and JSON body."""

    script = []
    requests = []
    sock = None

    def __init__(self, host, port=None, timeout=None):
        self.host = host
        self.port = port
        self.timeout = timeout

    def request(self, method, path, body=None, headers=None):
        parsed = json.loads(body) if body else None
        RecordingConn.requests.append({
            "host": self.host,
            "port": self.port,
            "method": method,
            "path": path,
            "headers": dict(headers or {}),
            "body": parsed,
        })

    def getresponse(self):
        return FakeResp(RecordingConn.script.pop(0))

    def close(self):
        pass


class FakeStartHandler:
    """Minimal Handler stand-in for Handler._start()."""

    def __init__(self, body):
        self.body = body
        self.out = None

    def _json_body(self, *a):
        return self.body

    def _json(self, code, obj):
        self.out = (code, obj)


def _write_models_file(path, models, aliases=None):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        json.dump({
            "models": models,
            "aliases": aliases or {},
            "policy": dict(registry.DEFAULT_POLICY),
        }, f)


class MultiModelJobAndRoutingTests(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.dir, True)
        self.st = store.Store(self.dir)
        self.tele = _telemetry.Telemetry(os.path.join(self.dir, "t.db"))
        self.conn = connectors.Connectors(self.st, self.dir, {}, lambda e: False)
        RecordingConn.script = []
        RecordingConn.requests = []
        patches = [
            mock.patch.object(server, "STORE", self.st),
            mock.patch.object(server, "TELE", self.tele),
            mock.patch.object(server, "CONN", self.conn),
            mock.patch.object(server.NOTIFY, "update", lambda *a, **k: None),
            mock.patch.object(server.Job, "save", lambda self: None),
            mock.patch.object(server.Job, "_notify", lambda *a: None),
            mock.patch.object(server, "lora_loaded", lambda: True),
            mock.patch.object(server, "context_window", lambda *a: None),
            mock.patch.object(server.http.client, "HTTPConnection", RecordingConn),
            mock.patch.dict(server.JOBS, clear=True),
        ]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)

    def test_job_run_and_compact_preserve_req_model(self):
        RecordingConn.script = [text_reply("Summary."), text_reply("Done.")]
        job = server.Job("jobmodel01", None, chat_id="chat-1", msg_id="a1")
        plan = {
            "through": "u0",
            "auto": True,
            "before": 5000,
            "source": [{"role": "system", "content": "sys"}, {"role": "user", "content": "hi"}],
            "rebuild": lambda: [{"role": "system", "content": "sys"}, {"role": "user", "content": "next"}],
        }
        job.run({"model": "custom-7b:unfiltered"}, False, [{"role": "user", "content": "next"}], compact=plan)
        self.assertEqual(job.status, "done")
        self.assertEqual(len(RecordingConn.requests), 2)
        self.assertEqual(RecordingConn.requests[0]["body"]["model"], "custom-7b:unfiltered")
        self.assertEqual(RecordingConn.requests[1]["body"]["model"], "custom-7b:unfiltered")

        RecordingConn.requests.clear()
        RecordingConn.script = [text_reply("Hi")]
        job2 = server.Job("jobmodel02", None, chat_id="chat-2", msg_id="a2")
        job2.run({"model": "qwen-coder-14b"}, False, [{"role": "user", "content": "code"}])
        self.assertEqual(RecordingConn.requests[0]["body"]["model"], "qwen-coder-14b")

    def test_start_selects_chat_model_and_radiance_lora(self):
        captured = []

        def fake_thread(target=None, args=(), **k):
            class T:
                def start(self_t):
                    captured.append(args[0])
            return T()

        owner = store.owner_key("me@x")
        settings = server.ensure_settings(owner)
        unfiltered = next(p for p in settings["profiles"] if p["id"] == "unfiltered")
        self.assertGreater(unfiltered["lora"], 0)

        doc = {
            "id": "chat-m1",
            "title": "Test",
            "profile": "unfiltered",
            "messages": [
                {"id": "u1", "role": "user", "text": "hello"},
                {"id": "a1", "role": "assistant", "content": "", "streaming": True},
            ],
        }
        h = FakeStartHandler({
            "chat": copy.deepcopy(doc),
            "rev": None,
            "assistant_id": "a1",
            "web": False,
            "params": {"model": "  my-model-30b  ", "lora": [{"id": 0, "scale": 1.0}]},
        })
        with mock.patch.object(server.threading, "Thread", fake_thread), \
                mock.patch.dict(server._LORA_PROTO, {"protocol": "radiance", "adapter": "unfiltered"}):
            server.Handler._start(h, "me@x", owner)

        self.assertEqual(h.out[0], 201)
        self.assertEqual(captured[-1]["model"], "my-model-30b:unfiltered")
        self.assertNotIn("lora", captured[-1])
        saved = self.st.get_chat(owner, "chat-m1")
        self.assertEqual(saved["model"], "my-model-30b")

        # Next turn without params.model keeps chat["model"]
        doc2 = copy.deepcopy(saved)
        rev2 = doc2.pop("rev")
        doc2["messages"] += [
            {"id": "u2", "role": "user", "text": "again"},
            {"id": "a2", "role": "assistant", "content": "", "streaming": True},
        ]
        h2 = FakeStartHandler({
            "chat": doc2,
            "rev": rev2,
            "assistant_id": "a2",
            "web": False,
            "params": {},
        })
        with mock.patch.object(server.threading, "Thread", fake_thread):
            server.Handler._start(h2, "me@x", owner)
        self.assertEqual(h2.out[0], 201)
        self.assertEqual(captured[-1]["model"], "my-model-30b")

    def _start_with(self, params, mode=None, chat_id="chat-mode", profile="normal", files=None, extra=None):
        captured = []

        def fake_thread(target=None, args=(), **k):
            class T:
                def start(self_t):
                    captured.append(args[0])
            return T()

        owner = store.owner_key("me@x")
        server.ensure_settings(owner)
        user = {"id": "u1", "role": "user", "text": "hello"}
        if files:
            user["files"] = files
        req = {"chat": {"id": chat_id, "title": "T", "profile": profile,
                        "messages": [user, {"id": "a1", "role": "assistant", "content": "", "streaming": True}]},
               "rev": None, "assistant_id": "a1", "web": False, "params": params}
        if mode is not None:
            req["mode"] = mode
        h = FakeStartHandler(req)
        with mock.patch.object(server.threading, "Thread", fake_thread), \
                mock.patch.object(server, "_effort_levels", lambda mid: ["low", "high", "xhigh"]), \
                mock.patch.object(server, "_model_thinks", lambda mid: True), \
                mock.patch.object(server, "_broker_ready_models", lambda: (extra or {}).get("loaded", frozenset())):
            server.Handler._start(h, "me@x", owner)
        self.assertEqual(h.out[0], 201, h.out)
        return captured[-1], self.st.get_chat(owner, chat_id)

    def test_start_mode_sets_model_and_effort_without_pinning_chat(self):
        body, saved = self._start_with({}, mode="balanced")
        self.assertEqual(body["model"], server.MODEL_ID)
        self.assertEqual(body["reasoning_effort"], "low")
        self.assertNotIn("model", saved)
        self.assertEqual(saved["messages"][1]["mode"], "balanced")
        self.assertNotIn("mode", body)

        body, saved = self._start_with({}, mode="fast", chat_id="chat-fast")
        self.assertEqual(body["reasoning_effort"], "off")
        self.assertEqual((body["temperature"], body["top_p"], body["presence_penalty"]), (0.7, 0.8, 1.5))
        self.assertEqual(saved["messages"][1]["mode"], "fast")

        body, _ = self._start_with({}, mode="nonsense", chat_id="chat-odd")
        self.assertEqual(body["reasoning_effort"], "low")

    def test_start_mode_budget_on_template_without_levels(self):
        with mock.patch.object(server, "resolve_chat_mode",
                               lambda mode, msgs, lora: {"mode": "balanced", "model": server.MODEL_ID,
                                                         "reasoning_effort": "high",
                                                         "reasoning_budget_tokens": 1024, "sampling": {}}):
            body, _ = self._start_with({}, mode="balanced", chat_id="chat-budget")
        self.assertEqual(body["reasoning_budget_tokens"], 1024)

    def test_page_cannot_send_a_budget(self):
        body, _ = self._start_with({"reasoning_effort": "high", "reasoning_budget_tokens": 5}, chat_id="chat-nob")
        self.assertNotIn("reasoning_budget_tokens", body)

    def test_explicit_model_or_effort_wins_over_mode(self):
        body, saved = self._start_with({"reasoning_effort": "xhigh"}, mode="fast", chat_id="chat-e")
        self.assertEqual(body["reasoning_effort"], "xhigh")
        self.assertNotIn("temperature", body)
        self.assertNotIn("mode", saved["messages"][1])
        body, saved = self._start_with({"model": "other-model"}, mode="quality", chat_id="chat-m")
        self.assertEqual(body["model"], "other-model")
        self.assertNotIn("reasoning_effort", body)
        self.assertEqual(saved["model"], "other-model")

    def test_resolve_chat_mode_uses_registry_and_loaded_set(self):
        models_path = os.path.join(self.dir, "models.json")
        _write_models_file(models_path, {
            server.MODEL_ID: {"name": "Main", "est_total_gb": 20.0},
            "small": {"name": "Small", "pinned": True, "est_total_gb": 3.0},
            "big": {"name": "Big", "est_total_gb": 40.0},
            "eyes": {"name": "Eyes", "vision": True, "est_total_gb": 10.0},
        }, {"shiel:default": server.MODEL_ID, "shiel:fast": "small", "shiel:quality": "big",
            "shiel:vision": "eyes"})
        reg = registry.RegistryStore(config_path=models_path, stack_path=os.path.join(self.dir, "s.json"),
                                     webui_path=os.path.join(self.dir, "w.json"),
                                     api_proxy_path=os.path.join(self.dir, "a.json"))
        user = [{"role": "user", "text": "hi"}]
        pic = [{"role": "user", "text": "look", "files": [{"id": "f1", "kind": "image"}]}]
        with mock.patch.object(server, "_runtime_registry", lambda: reg), \
                mock.patch.object(server, "_effort_levels", lambda mid: None), \
                mock.patch.object(server, "_model_thinks", lambda mid: True):
            with mock.patch.object(server, "_broker_ready_models", lambda: frozenset({"small"})):
                self.assertEqual(server.resolve_chat_mode("fast", user, False)["model"], "small")
                self.assertEqual(server.resolve_chat_mode("fast", user, True)["model"], server.MODEL_ID)
                self.assertEqual(server.resolve_chat_mode("fast", pic, False)["model"], "eyes")
            with mock.patch.object(server, "_broker_ready_models", lambda: frozenset()):
                self.assertEqual(server.resolve_chat_mode("fast", user, False)["model"], server.MODEL_ID)
                q = server.resolve_chat_mode("quality", user, False)
                self.assertEqual((q["model"], q["reasoning_effort"]), ("big", "high"))
                b = server.resolve_chat_mode("balanced", user, False)
                self.assertEqual((b["model"], b["reasoning_effort"], b["reasoning_budget_tokens"]),
                                 (server.MODEL_ID, "high", 1024))

    def test_effort_levels_read_and_cached(self):
        calls = []

        def fake_upstream_json(path, **k):
            calls.append(path)
            return 200, {"chat_template_caps": {"reasoning_effort_levels": ["low", "high"]}}
        with mock.patch.dict(server._EFFORT_LEVELS, clear=True), \
                mock.patch.object(server, "upstream_json", fake_upstream_json):
            self.assertEqual(server._effort_levels(server.MODEL_ID), ["low", "high"])
            self.assertEqual(server._effort_levels(server.MODEL_ID), ["low", "high"])
            self.assertEqual(calls, ["/props"])
        with mock.patch.dict(server._EFFORT_LEVELS, clear=True), \
                mock.patch.object(server, "upstream_json",
                                  lambda path, **k: (200, {"model_alias": server.MODEL_ID,
                                                           "chat_template_caps": {"reasoning_effort_levels": ["low"]}})):
            self.assertIsNone(server._effort_levels("someone-else"))   # /props answered for another model
        with mock.patch.dict(server._EFFORT_LEVELS, clear=True), \
                mock.patch.object(server, "upstream_json", mock.Mock(side_effect=OSError)):
            self.assertIsNone(server._effort_levels(server.MODEL_ID))

    def test_controls_default(self):
        self.assertEqual(server._controls({}), "simple")
        self.assertEqual(server._controls({"effort": "high"}), "simple")   # the old default, saved by every page
        self.assertEqual(server._controls({"effort": "low"}), "advanced")
        self.assertEqual(server._controls({"effort": "off"}), "advanced")
        self.assertEqual(server._controls({"effort": "high", "controls": "simple"}), "simple")
        self.assertEqual(server._controls({"controls": "advanced"}), "advanced")
        self.assertEqual(server._controls({"controls": "bogus"}), "simple")

    def test_round_sends_chat_id_header_and_emits_sse_comment_statuses(self):
        stream = (
            b": loading model...\n\n"
            b": loading model...\n\n"
            b": warming kv cache\n\n"
            + text_reply("Hello ", "world!")
        )
        RecordingConn.script = [stream]
        job = server.Job("jobstatus1", None, chat_id="chat-affinity-42", msg_id="a1")
        job.run({"model": "secondary-7b"}, False, [{"role": "user", "content": "hi"}])

        self.assertEqual(job.status, "done")
        self.assertEqual(RecordingConn.requests[0]["headers"].get("X-Shiel-Chat-Id"), "chat-affinity-42")
        self.assertEqual(RecordingConn.requests[0]["headers"].get("X-Shiel-Job-Id"), "jobstatus1")
        statuses = [e["status"] for e in job.events if "status" in e and not e.get("done")]
        self.assertEqual(statuses, ["loading model...", "warming kv cache"])
        text = "".join(e["c"] for e in job.events if "c" in e)
        self.assertEqual(text, "Hello world!")

    def test_chat_upstream_parts_prefers_broker_when_configured(self):
        with mock.patch.dict(server.CFG, {"broker": "http://127.0.0.1:8088", "api_models_from": ""}, clear=False):
            parts = server._chat_upstream_parts()
            self.assertEqual((parts.hostname, parts.port), ("127.0.0.1", 8088))
        with mock.patch.dict(server.CFG, {"broker": "", "use_broker_for_chat": True, "api_models_from": "http://127.0.0.1:8089"}, clear=False):
            parts = server._chat_upstream_parts()
            self.assertEqual((parts.hostname, parts.port), ("127.0.0.1", 8089))
        with mock.patch.dict(server.CFG, {"broker": "", "use_broker_for_chat": False, "api_models_from": "http://127.0.0.1:8089"}, clear=False):
            self.assertEqual(server._chat_upstream_parts(), server.UP)


class ContextAndFastModelTests(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.dir, True)
        self.models_path = os.path.join(self.dir, "models.json")
        _write_models_file(
            self.models_path,
            models={
                server.MODEL_ID: {"name": "Primary", "engine": "llama", "ctx": 32768},
                "secondary-16k": {"name": "Secondary 16K", "engine": "llama", "ctx": 16384, "est_total_gb": 8.0},
                "huge-ctx": {"name": "Huge", "engine": "llama", "ctx": 9999999, "est_total_gb": 12.0},
                "fast-2b": {"name": "Fast 2B", "engine": "llama", "ctx": 8192, "pinned": True, "est_total_gb": 2.0},
            },
            aliases={"shiel:fast": "fast-2b"},
        )
        self.reg = registry.RegistryStore(config_path=self.models_path)
        patches = [
            mock.patch.object(server, "RUNTIME_REGISTRY", self.reg),
            mock.patch.dict(server._ctx_window, {"at": 0.0, "value": None}),
            mock.patch.dict(server._ctx_windows, {}, clear=True),
        ]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)

    def test_context_window_caches_per_model_and_respects_registry_ctx(self):
        props_calls = []

        def fake_upstream_json(path, **k):
            props_calls.append(path)
            return 200, {"default_generation_settings": {"n_ctx": 65536}}

        with mock.patch.object(server, "upstream_json", fake_upstream_json):
            self.assertEqual(server.context_window(), 65536)
            self.assertEqual(server.context_window("secondary-16k"), 16384)
            self.assertEqual(server.context_window("huge-ctx"), compaction.MAX_WINDOW)
            self.assertEqual(len(props_calls), 1)  # secondary models came from registry, not /props

        # Default model falls back to registry ctx when /props is unavailable
        server._ctx_window.update(at=0.0, value=None)
        with mock.patch.object(server, "upstream_json", side_effect=OSError("down")):
            self.assertEqual(server.context_window(), 32768)

    def test_fast_model_helpers_fallback_to_default_model_on_error(self):
        self.assertEqual(server.fast_model_id(), "fast-2b")
        calls = []

        def fake_upstream(path, method, body, timeout=10):
            calls.append(body["model"])
            if body["model"] == "fast-2b":
                return 503, {"error": "busy"}
            return 200, {"choices": [{"message": {"content": "Title: Fallback title\nGist: Worked via primary."}}]}

        chat = {"id": "c1", "messages": [{"role": "user", "text": "hello world"}]}
        with mock.patch.object(server, "upstream_json", fake_upstream), \
                mock.patch.object(server, "record_usage", lambda *a, **k: None):
            title, gist = server.make_title(chat)
        self.assertEqual(calls, ["fast-2b", server.MODEL_ID])
        self.assertEqual((title, gist), ("Fallback title", "Worked via primary."))


class HelperModelFollowsLoadedTests(unittest.TestCase):
    def setUp(self):
        p = mock.patch.dict(server._BROKER_LOADED, {"at": 0.0, "ids": None})
        p.start()
        self.addCleanup(p.stop)

    def _status(self, *loaded):
        return (200, {"models": [{"model_id": m, "state": "loaded"} for m in loaded]
                      + [{"model_id": "idle-model", "state": "unloaded"}]})

    def test_helper_uses_the_loaded_model_instead_of_swapping(self):
        with mock.patch.object(server, "broker_origin", return_value="http://127.0.0.1:8081"), \
                mock.patch.object(server, "broker_json", return_value=self._status("test-27b")) as bj:
            self.assertEqual(server.fast_model_id(), "test-27b")
            self.assertEqual(server.fast_model_id(), "test-27b")
            self.assertEqual(bj.call_count, 1)  # cached

    def test_helper_keeps_default_when_it_is_loaded_or_nothing_is(self):
        with mock.patch.object(server, "broker_origin", return_value="http://127.0.0.1:8081"), \
                mock.patch.object(server, "broker_json", return_value=self._status("other", server.MODEL_ID)):
            self.assertEqual(server.fast_model_id(), server.MODEL_ID)
        server._BROKER_LOADED.update(at=0.0, ids=None)
        with mock.patch.object(server, "broker_origin", return_value="http://127.0.0.1:8081"), \
                mock.patch.object(server, "broker_json", return_value=self._status()):
            self.assertEqual(server.fast_model_id(), server.MODEL_ID)
        server._BROKER_LOADED.update(at=0.0, ids=None)
        with mock.patch.object(server, "broker_origin", return_value=None):
            self.assertEqual(server.fast_model_id(), server.MODEL_ID)


class HandlerMultiModelEndpointsTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.httpd = server.ThreadingHTTPServer(("127.0.0.1", 0), server.Handler)
        threading.Thread(target=cls.httpd.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        cls.httpd.shutdown()

    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.dir, True)
        self.models_path = os.path.join(self.dir, "models.json")
        _write_models_file(
            self.models_path,
            models={
                server.MODEL_ID: {"name": "Primary 35B", "engine": "llama", "ctx": 65536, "vision": True, "est_total_gb": 22.0},
                "coder-7b": {"name": "Coder 7B", "engine": "llama", "ctx": 32768, "pinned": True, "est_total_gb": 5.0},
            },
            aliases={"shiel:fast": "coder-7b"},
        )
        self.reg = registry.RegistryStore(config_path=self.models_path)
        self.cfg_patch = mock.patch.dict(server.CFG, {
            "admins": ["admin@x"],
            "broker": "",
            "api_models_from": "",
        }, clear=False)
        self.reg_patch = mock.patch.object(server, "RUNTIME_REGISTRY", self.reg)
        self.up_patch = mock.patch.object(server, "upstream_json", side_effect=OSError("no upstream"))
        self.cfg_patch.start()
        self.reg_patch.start()
        self.up_patch.start()
        self.addCleanup(self.cfg_patch.stop)
        self.addCleanup(self.reg_patch.stop)
        self.addCleanup(self.up_patch.stop)

    def req(self, method, path, body=None, email="user@x", headers=None):
        hdrs = dict(headers or {})
        raw = None
        if body is not None:
            raw = json.dumps(body).encode("utf-8")
            hdrs.setdefault("Content-Type", "application/json")
        with mock.patch.object(server.Handler, "_authorize", lambda self: (True, email)):
            c = http.client.HTTPConnection(*self.httpd.server_address, timeout=5)
            c.request(method, path, body=raw, headers=hdrs)
            r = c.getresponse()
            data = json.loads(r.read() or b"null")
            c.close()
            return r.status, data

    def test_greeting_endpoint_answers(self):
        # The handler has no .account (reply jobs do): this crashed, and the tunnel showed a 502.
        with mock.patch.object(server, "greeting_line", return_value="Hi there") as line:
            st, doc = self.req("GET", "/api/profiles/normal/greeting")
        self.assertEqual((st, doc), (200, {"line": "Hi there"}))
        self.assertEqual(line.call_args.args[3], "user@x")

    def test_models_and_config_return_multimodel_metadata(self):
        st, models_doc = self.req("GET", "/api/models", email="user@x")
        self.assertEqual(st, 200)
        self.assertEqual(models_doc["default"], server.MODEL_ID)
        self.assertTrue(models_doc["multi_model"])
        self.assertEqual([m["id"] for m in models_doc["models"]], [server.MODEL_ID, "coder-7b"])
        self.assertIn("shiel:fast", models_doc["aliases"])

        st, cfg_doc = self.req("GET", "/api/config", email="user@x")
        self.assertEqual(st, 200)
        self.assertTrue(cfg_doc["multi_model"])
        self.assertEqual(len(cfg_doc["models"]), 2)
        self.assertIn("effort_levels", cfg_doc)
        self.assertIn("thinking", cfg_doc)

        # levels are asked of the default model and loaded ones only: /props must never load a model
        asked = []

        def levels(mid):
            asked.append(mid)
            return {server.MODEL_ID: ["low", "high"], "coder-7b": []}.get(mid)
        online = {"models": [{"id": server.MODEL_ID, "state": "loaded"}, {"id": "coder-7b", "state": "sleeping"}],
                  "multi_model": True, "default": server.MODEL_ID, "aliases": {}}
        with mock.patch.object(server, "_effort_levels", levels), \
                mock.patch.object(server, "upstream_json", lambda *a, **k: (200, {"data": []})), \
                mock.patch.object(server, "_probe_lora_upstream", lambda **k: False), \
                mock.patch.object(server, "_models_payload", lambda online=None: online_doc):
            online_doc = online
            st, cfg_doc = self.req("GET", "/api/config", email="user@x")
        self.assertEqual(cfg_doc["effort_levels"], {server.MODEL_ID: ["low", "high"]})
        self.assertEqual(asked, [server.MODEL_ID])
        online["models"][1]["state"] = "loaded"
        asked.clear()
        with mock.patch.object(server, "_effort_levels", levels), \
                mock.patch.object(server, "upstream_json", lambda *a, **k: (200, {"data": []})), \
                mock.patch.object(server, "_probe_lora_upstream", lambda **k: False), \
                mock.patch.object(server, "_models_payload", lambda online=None: online_doc):
            st, cfg_doc = self.req("GET", "/api/config", email="user@x")
        self.assertEqual(cfg_doc["effort_levels"], {server.MODEL_ID: ["low", "high"], "coder-7b": []})

        # Broker-backed /api/models prefers live Broker state when reachable
        broker_reply = {
            "default": server.MODEL_ID,
            "aliases": {"shiel:fast": "coder-7b"},
            "models": [
                {"id": server.MODEL_ID, "name": "Primary 35B", "state": "loaded", "vision": True, "ctx": 65536, "est_total_gb": 22.0},
                {"id": "coder-7b", "name": "Coder 7B", "state": "sleeping", "pinned": True, "ctx": 32768, "est_total_gb": 5.0},
            ],
        }
        with mock.patch.dict(server.CFG, {"broker": "http://127.0.0.1:8088"}, clear=False), \
                mock.patch.object(server, "broker_json", return_value=(200, broker_reply)):
            st, live = self.req("GET", "/api/models", email="user@x")
        self.assertEqual(st, 200)
        self.assertEqual([m["state"] for m in live["models"]], ["loaded", "sleeping"])

    def test_config_and_chat_default_follow_the_broker_default(self):
        broker_reply = {
            "default": "coder-7b",
            "aliases": {},
            "models": [
                {"id": server.MODEL_ID, "name": "Primary 35B", "state": "sleeping"},
                {"id": "coder-7b", "name": "Coder 7B", "state": "loaded"},
            ],
        }
        asked = []

        def levels(mid):
            asked.append(mid)
            return ["low"]
        server._DEFAULT_MODEL.update(at=0.0, id="")
        self.addCleanup(server._DEFAULT_MODEL.update, at=0.0, id="")
        with mock.patch.dict(server.CFG, {"broker": "http://127.0.0.1:8088"}, clear=False), \
                mock.patch.object(server, "broker_json", return_value=(200, broker_reply)) as bj, \
                mock.patch.object(server, "_effort_levels", levels), \
                mock.patch.object(server, "upstream_json", lambda *a, **k: (200, {"data": []})), \
                mock.patch.object(server, "_probe_lora_upstream", lambda **k: False):
            st, cfg_doc = self.req("GET", "/api/config", email="user@x")
            self.assertEqual(st, 200)
            self.assertEqual((cfg_doc["model_id"], cfg_doc["model"]), ("coder-7b", "Coder 7B"))
            self.assertEqual(asked, ["coder-7b"])
            self.assertIn("coder-7b", cfg_doc["effort_levels"])
            # requests that name no model use it too, cached between calls
            server._DEFAULT_MODEL.update(at=0.0, id="")
            bj.reset_mock()
            self.assertEqual(server.default_model_id(), "coder-7b")
            self.assertEqual(server.default_model_id(), "coder-7b")
            self.assertEqual(bj.call_count, 1)
        # an unreachable broker falls back to the configured model
        server._DEFAULT_MODEL.update(at=0.0, id="")
        with mock.patch.dict(server.CFG, {"broker": "http://127.0.0.1:8088"}, clear=False), \
                mock.patch.object(server, "broker_json", return_value=(0, None)):
            self.assertEqual(server.default_model_id(), server.MODEL_ID)

    def test_runtime_status_and_discover_enforce_admin_and_fallback(self):
        self.assertEqual(self.req("GET", "/api/runtime/status", email="user@x")[0], 403)
        self.assertEqual(self.req("POST", "/api/models/discover", {}, email="user@x")[0], 403)
        self.assertEqual(self.req("POST", "/api/models/load", {"model": "coder-7b"}, email="user@x")[0], 403)
        self.assertEqual(self.req("PUT", "/api/models", {"aliases": {}}, email="user@x")[0], 403)

        st, status_doc = self.req("GET", "/api/runtime/status", email="admin@x")
        self.assertEqual(st, 200)
        self.assertIn("memory", status_doc)
        self.assertEqual(status_doc["queued_turns"], 0)
        self.assertEqual(status_doc["warnings"], list(self.reg.warnings))
        self.assertEqual(len(status_doc["models"]), 2)

        fake_spec = registry.ModelSpec(id="found-gguf", name="Found GGUF", path="/tmp/found.gguf", ctx=8192)
        with mock.patch.object(server.registry, "discover_local_models", return_value=[fake_spec]):
            st, disc = self.req("POST", "/api/models/discover", {}, email="admin@x")
        self.assertEqual(st, 200)
        self.assertEqual([m["id"] for m in disc["models"]], ["found-gguf"])

        # /api/models/load requires a broker when none is configured
        st, err = self.req("POST", "/api/models/load", {"model": "coder-7b"}, email="admin@x")
        self.assertEqual(st, 503)

        # With broker configured, /api/models/load forwards to /api/runtime/models/load
        with mock.patch.dict(server.CFG, {"broker": "http://127.0.0.1:8088"}, clear=False), \
                mock.patch.object(server, "broker_json", return_value=(200, {"state": "loaded"})) as bj:
            st, loaded = self.req("POST", "/api/models/load", {"model": "coder-7b"}, email="admin@x")
        self.assertEqual(st, 200)
        self.assertEqual(loaded["state"], "loaded")
        bj.assert_called_once()
        self.assertEqual(bj.call_args[0][:2], ("POST", "/api/runtime/models/load"))

        # PUT /api/models updates local RegistryStore when no broker is configured
        st, put_res = self.req("PUT", "/api/models", {"aliases": {"shiel:fast": server.MODEL_ID}}, email="admin@x")
        self.assertEqual(st, 200)
        self.assertEqual(self.reg.aliases()["shiel:fast"]["model"], server.MODEL_ID)

    def test_internal_image_reclaim_auth_and_wiring(self):
        fake_svc = mock.Mock()
        fake_svc.reclaim_now.return_value = True

        def call_reclaim(headers=None, peer="127.0.0.1"):
            c = http.client.HTTPConnection(*self.httpd.server_address, timeout=5)
            c.request("POST", "/api/internal/image/reclaim", body=b"{}", headers=headers or {"Content-Type": "application/json"})
            r = c.getresponse()
            data = json.loads(r.read() or b"null")
            c.close()
            return r.status, data

        with mock.patch.object(server.imagegen, "SERVICE", fake_svc):
            # Missing or wrong key rejected (hermetic.py writes sk-test-not-a-real-key)
            self.assertEqual(call_reclaim()[0], 401)
            self.assertEqual(call_reclaim({"Authorization": "Bearer wrong"})[0], 401)
            # Proxy headers rejected even with valid key
            self.assertEqual(call_reclaim({"Authorization": "Bearer sk-test-not-a-real-key", "X-Forwarded-For": "1.2.3.4"})[0], 403)
            # Valid key from loopback succeeds and invokes reclaim_now()
            st, res = call_reclaim({"Authorization": "Bearer sk-test-not-a-real-key"})
            self.assertEqual((st, res), (200, {"reclaimed": True}))
            fake_svc.reclaim_now.assert_called_once()

        # Non-loopback client_address is rejected directly
        h = server.Handler.__new__(server.Handler)
        h.client_address = ("192.168.1.50", 12345)
        h.headers = {"Authorization": "Bearer sk-test-not-a-real-key"}
        sent = []
        h._json = lambda code, obj: sent.append((code, obj))
        h._internal_image_reclaim()
        self.assertEqual(sent[0][0], 403)

        # Startup wiring populates imagegen.CFG["broker"] and reclaim_url when unconfigured
        with mock.patch.dict(server.CFG, {"broker": "http://127.0.0.1:8088", "port": 8099}, clear=False), \
                mock.patch.dict(server.imagegen.CFG, {"broker": "", "reclaim_url": ""}, clear=False):
            server._wire_imagegen_broker()
            self.assertEqual(server.imagegen.CFG["broker"], "http://127.0.0.1:8088")
            self.assertEqual(server.imagegen.CFG["reclaim_url"], "http://127.0.0.1:8099/api/internal/image/reclaim")


if __name__ == "__main__":
    unittest.main()
