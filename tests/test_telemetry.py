"""Tests for telemetry.py, the admin routes' helpers (admin.py) and the API proxy's token metering.
Run:  venv/bin/python -m unittest discover tests"""
import http.client
import json
import os
import sys
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import hermetic  # noqa: E402,F401  (first: a scratch config dir, never ~/.config/shiel)
from shiel.accounts import admin  # noqa: E402
import api_proxy  # noqa: E402
from shiel.ops import telemetry  # noqa: E402


class Helpers(unittest.TestCase):
    def test_routes_group_ids(self):
        cases = {
            "/api/chats/abcdEF": "/api/chats/:id",
            "/api/jobs/Xyz_abc-12/events": "/api/jobs/:id/events",
            "/api/profiles/unfiltered/memories/m12": "/api/profiles/:id/memories/:id",
            "/api/image/files/rAbc.png": "/api/image/files/:id.png",
            "/api/image/loras/foo bar.safetensors/preview": "/api/image/loras/:name/preview",
            "/api/code/sessions/abc-123/prompt": "/api/code/sessions/:id/prompt",
            "/api/settings?x=1": "/api/settings",
        }
        for path, route in cases.items():
            self.assertEqual(telemetry.route_of(path), route, path)

    def test_actions(self):
        self.assertEqual(admin.action_kind("DELETE", "/api/chats/:id"), "chat.delete")
        self.assertEqual(admin.action_kind("DELETE", "/api/profiles/:id/memories/:id"), "memory.delete")
        self.assertEqual(admin.action_kind("POST", "/api/code/sessions/:id/prompt"), "code.prompt")
        self.assertIsNone(admin.action_kind("PUT", "/api/chats/:id"))   # autosaves are not activity
        self.assertIsNone(admin.action_kind("GET", "/api/chats"))

    def test_tokens_from(self):
        timings = {"timings": {"cache_n": 20, "prompt_n": 4, "predicted_n": 7}}
        self.assertEqual(telemetry.tokens_from(timings), (24, 20, 7))
        openai = {"usage": {"prompt_tokens": 24, "completion_tokens": 7, "prompt_tokens_details": {"cached_tokens": 20}}}
        self.assertEqual(telemetry.tokens_from(openai), (24, 20, 7))
        anthropic = {"type": "message_start", "message": {"usage": {"input_tokens": 10, "output_tokens": 1}}}
        self.assertEqual(telemetry.tokens_from(anthropic), (10, 0, 1))
        self.assertIsNone(telemetry.tokens_from({"choices": []}))

    def test_devices(self):
        self.assertEqual(telemetry.device_of("Mozilla/5.0 (iPhone; CPU iPhone OS 18_0 like Mac OS X) AppleWebKit/605.1.15 "
                                             "(KHTML, like Gecko) Version/18.0 Mobile/15E148 Safari/604.1"), "Safari on iPhone")
        self.assertEqual(telemetry.device_of("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
                                             "(KHTML, like Gecko) Chrome/140.0 Safari/537.36"), "Chrome on Mac")
        self.assertEqual(telemetry.device_of("curl/8.7.1"), "curl")

    def test_admins(self):
        cfg = {"require_access": True, "admins": ["Boss@Example.com"]}
        self.assertTrue(telemetry.is_admin("boss@example.com", cfg))
        self.assertFalse(telemetry.is_admin("someone@example.com", cfg))
        self.assertFalse(telemetry.is_admin(None, cfg))
        self.assertTrue(telemetry.is_admin(None, {"require_access": False}))


class SpeedFrom(unittest.TestCase):
    LLAMA = {"choices": [], "timings": {"cache_n": 20, "prompt_n": 4, "prompt_ms": 80.0, "prompt_per_second": 50.0,
                                        "predicted_n": 7, "predicted_per_second": 31.5}}
    OMLX = {"choices": [], "usage": {"prompt_tokens": 24, "completion_tokens": 7, "total_tokens": 31,
                                     "prompt_tokens_details": {"cached_tokens": 20},
                                     "time_to_first_token": 0.35, "prompt_eval_duration": 0.3,
                                     "generation_duration": 0.2, "prompt_tokens_per_second": 13.3,
                                     "generation_tokens_per_second": 35.0}}

    def test_llama_timings(self):
        self.assertEqual(telemetry.speed_from(self.LLAMA),
                         {"gen_tps": 31.5, "prompt_tps": 50.0, "ttft_s": 0.08, "cached": 20, "prompt_n": 4})

    def test_omlx_final_stream_chunk_and_non_streaming(self):
        want = {"gen_tps": 35.0, "prompt_tps": 13.3, "ttft_s": 0.35, "cached": 20, "prompt_n": 4}
        self.assertEqual(telemetry.speed_from(self.OMLX), want)
        full = {"choices": [{"message": {"content": "hi"}}], "usage": self.OMLX["usage"]}
        self.assertEqual(telemetry.speed_from(full), want)

    def test_missing_and_zero_fields(self):
        u = dict(self.OMLX["usage"])
        del u["generation_tokens_per_second"], u["time_to_first_token"]
        sp = telemetry.speed_from({"usage": u})
        self.assertNotIn("gen_tps", sp)
        self.assertEqual(sp["ttft_s"], 0.3)     # falls back to prompt_eval_duration
        self.assertEqual(telemetry.speed_from({"usage": {"prompt_tokens": 0, "completion_tokens": 0}}), {})
        self.assertEqual(telemetry.speed_from({"usage": {"generation_tokens_per_second": "x"}}), {})
        self.assertEqual(telemetry.speed_from({"choices": []}), {})
        self.assertEqual(telemetry.speed_from(None), {})

    def test_timings_win_over_usage(self):
        both = {**self.LLAMA, "usage": self.OMLX["usage"]}
        self.assertEqual(telemetry.speed_from(both)["gen_tps"], 31.5)

    def test_server_job_reads_omlx_tps(self):
        import re
        src = open(os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "server.py")).read()
        self.assertRegex(src, r"telemetry\.speed_from\(j\)")
        self.assertIsNone(re.search(r'j\.get\("timings"\)', src))

    def test_engine_bench_reads_omlx_usage(self):
        import engine_bench
        body = json.dumps({"choices": [{"message": {"content": "hello there"}}], "usage": self.OMLX["usage"]}).encode()

        class H(BaseHTTPRequestHandler):
            def do_POST(self):
                self.send_response(200)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *a):
                pass
        srv = ThreadingHTTPServer(("127.0.0.1", 0), H)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        self.addCleanup(srv.server_close)
        self.addCleanup(srv.shutdown)
        r = engine_bench._measure_chat_completion(f"http://127.0.0.1:{srv.server_address[1]}", "m", "hi", 8)
        self.assertEqual(r, {"prefill_tok_s": 13.3, "decode_tok_s": 35.0, "ttft_ms": 350.0})


class Store(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.t = telemetry.Telemetry(os.path.join(self.dir.name, "t.db"))

    def tearDown(self):
        self.dir.cleanup()

    def test_sessions_activity_usage(self):
        t = self.t
        sid = t.session_id("a@x.com", {"sub": "u1", "iat": 1000}, "1.2.3.4", "curl/8")
        self.assertEqual(sid, t.session_id("a@x.com", {"sub": "u1", "iat": 1000}, "5.6.7.8", "curl/8"))  # same login
        self.assertNotEqual(sid, t.session_id("a@x.com", {"sub": "u1", "iat": 2000}, "1.2.3.4", "curl/8"))
        for _ in range(3):
            t.touch(sid, "a@x.com", "1.2.3.4", "NL", "curl/8", "Chat")
        t.request("a@x.com", sid, "GET", "/api/chats/abc123", 200, 12.5)
        t.request("a@x.com", sid, "GET", "/api/chats/def456", 500, 30)
        t.activity("a@x.com", "chat.reply", {"completion": 5}, sid)
        t.usage("a@x.com", "chat", "qwen4-35b-a3b", 100, 80, 20)
        t.usage(None, "api", "qwen4-35b-a3b-unfiltered", 50, 0, 10)
        t.usage("a@x.com", "chat", "m", 0, 0, 0)    # empty calls are not stored
        t.flush()
        online = t.online()
        self.assertEqual([(s["owner"], s["requests"], s["device"], s["area"]) for s in online], [("a@x.com", 3, "curl", "Chat")])
        kinds = {a["kind"] for a in t.activity_list()}
        self.assertEqual(kinds, {"session.start", "chat.reply"})      # one start for three requests
        tot = t.usage_totals(time.time() - 60)
        self.assertEqual((tot["calls"], tot["prompt"], tot["cached"], tot["completion"], tot["total"]), (2, 150, 80, 30, 180))
        self.assertEqual({r["key"] for r in t.usage_by("source", 0)}, {"chat", "api"})
        users = t.users(0)
        self.assertEqual([u["owner"] for u in users], ["a@x.com"])     # API usage has no account row
        self.assertEqual((users[0]["tokens"], users[0]["replies"], users[0]["requests"]), (120, 1, 2))
        routes = t.routes(0)
        self.assertEqual((routes[0]["route"], routes[0]["n"], routes[0]["errors"]), ("/api/chats/:id", 2, 1))
        series = t.usage_series(time.time() - 86400, 3600)
        self.assertEqual(sum(r["completion"] for r in series), 30)

    def test_prune(self):
        self.t.request("a", "s", "GET", "/api/x", 200, 1)
        self.t.flush()
        self.t.prune(now=time.time() + telemetry.KEEP_REQUESTS_S + 10)
        self.t.flush()
        self.assertEqual(self.t.routes(0), [])


class FakeLlama(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *a):
        pass

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers.get("Content-Length") or 0)))
        if body.get("stream"):
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Transfer-Encoding", "chunked")
            self.end_headers()
            pieces = [b'data: {"choices":[{"delta":{"content":"a"}}]}\n\n',
                      b'data: {"choices":[{"finish_reason":"stop","delta":{}}],"timings":{"cache_n":3,',
                      b'"prompt_n":7,"predicted_n":2}}\n\n', b"data: [DONE]\n\n"]   # a line split across chunks
            for piece in pieces:
                self.wfile.write(b"%x\r\n%s\r\n" % (len(piece), piece))
                self.wfile.flush()
            self.wfile.write(b"0\r\n\r\n")
            return
        data = json.dumps({"choices": [], "usage": {"prompt_tokens": 9, "completion_tokens": 4}}).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)


class ProxyMetering(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.up = ThreadingHTTPServer(("127.0.0.1", 0), FakeLlama)
        threading.Thread(target=self.up.serve_forever, daemon=True).start()
        key = os.path.join(self.dir.name, "api-key")
        with open(key, "w") as f:
            f.write("k\n")
        self.proxy = api_proxy.make_server("127.0.0.1", 0, {"upstream": "http://%s:%d" % self.up.server_address,
                                                            "models": {}, "api_key_path": key})
        self.proxy.tele = telemetry.Telemetry(os.path.join(self.dir.name, "t.db"))
        threading.Thread(target=self.proxy.serve_forever, daemon=True).start()

    def tearDown(self):
        for s in (self.proxy, self.up):
            s.shutdown()
            s.server_close()
        self.dir.cleanup()

    def post(self, body, headers=None):
        c = http.client.HTTPConnection(*self.proxy.server_address, timeout=10)
        c.request("POST", "/v1/chat/completions", body=json.dumps(body),
                  headers={"Content-Type": "application/json", "Authorization": "Bearer k", **(headers or {})})
        r = c.getresponse()
        r.read()
        c.close()
        time.sleep(0.1)
        self.proxy.tele.flush()

    def test_json_and_stream_replies_are_counted(self):
        self.post({"model": "qwen4-35b-a3b", "messages": []}, {"Cf-Ray": "abc"})
        self.post({"model": "qwen4-35b-a3b-unfiltered", "stream": True, "messages": []})
        rows = {r["key"]: r for r in self.proxy.tele.usage_by("source", 0)}
        self.assertEqual((rows["api"]["prompt"], rows["api"]["completion"]), (9, 4))
        self.assertEqual((rows["code"]["prompt"], rows["code"]["cached"], rows["code"]["completion"]), (10, 3, 2))
        models = {r["key"] for r in self.proxy.tele.usage_by("model", 0)}
        self.assertEqual(models, {"qwen4-35b-a3b", "qwen4-35b-a3b-unfiltered"})


if __name__ == "__main__":
    unittest.main()
