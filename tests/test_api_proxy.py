"""Tests for api_proxy.py: model names that pick LoRA settings, in front of a fake llama-server.
Run:  venv/bin/python -m unittest discover tests"""
import http.client
import json
import os
import sys
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import hermetic  # noqa: E402,F401  (first: a scratch config dir, never ~/.config/shiel)
import api_proxy  # noqa: E402

MODELS = {
    "qwen4-35b-a3b": {"lora": [{"id": 0, "scale": 0.0}]},
    "qwen4-35b-a3b-unfiltered": {"model": "qwen4-35b-a3b", "lora": [{"id": 0, "scale": 1.0}]},
}
LISTING = {"models": [{"name": "qwen4-35b-a3b", "model": "qwen4-35b-a3b", "type": "model"}],
           "object": "list",
           "data": [{"id": "qwen4-35b-a3b", "object": "model", "owned_by": "llamacpp"}]}


class FakeLlama(BaseHTTPRequestHandler):
    """Requires 'Bearer k' or x-api-key 'k'; records what it was sent."""
    protocol_version = "HTTP/1.1"
    seen = []

    def log_message(self, *a):
        pass

    def _send(self, status, obj):
        data = json.dumps(obj).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def _authed(self):
        if self.headers.get("Authorization") == "Bearer k" or self.headers.get("x-api-key") == "k":
            return True
        self._send(401, {"error": {"message": "Invalid API Key"}})
        return False

    def do_GET(self):
        if self.path == "/health":
            return self._send(200, {"status": "ok"})
        if not self._authed():
            return
        if self.path == "/v1/models":
            return self._send(200, LISTING)
        self._send(404, {"error": "nope"})

    def do_POST(self):
        body = self.rfile.read(int(self.headers.get("Content-Length") or 0))
        FakeLlama.seen.append((self.path, json.loads(body)))
        if not self._authed():
            return
        if json.loads(body).get("stream"):
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Transfer-Encoding", "chunked")
            self.end_headers()
            for piece in (b'data: {"c":"a"}\n\n', b'data: {"c":"b"}\n\n', b"data: [DONE]\n\n"):
                self.wfile.write(b"%x\r\n%s\r\n" % (len(piece), piece))
                self.wfile.flush()
            self.wfile.write(b"0\r\n\r\n")
            return
        self._send(200, {"ok": True})


class ApiProxy(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.up = ThreadingHTTPServer(("127.0.0.1", 0), FakeLlama)
        threading.Thread(target=cls.up.serve_forever, daemon=True).start()
        with open(os.path.join(hermetic.DIR, "proxy-master-key"), "w") as f:
            f.write("k\n")
        cfg = {"upstream": "http://%s:%d" % cls.up.server_address, "models": MODELS, "api_key_path": f.name}
        cls.proxy = api_proxy.make_server("127.0.0.1", 0, cfg)
        threading.Thread(target=cls.proxy.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        for s in (cls.proxy, cls.up):
            s.shutdown()
            s.server_close()

    def setUp(self):
        FakeLlama.seen.clear()

    def call(self, method, path, body=None, headers=None):
        c = http.client.HTTPConnection(*self.proxy.server_address, timeout=10)
        h = {"Authorization": "Bearer k", **(headers or {})}
        data = json.dumps(body).encode() if body is not None else None
        if data is not None:
            h["Content-Type"] = "application/json"
        try:
            c.request(method, path, body=data, headers=h)
            r = c.getresponse()
            return r.status, r.getheader("Content-Type"), r.read()
        finally:
            c.close()

    def sent(self):
        return FakeLlama.seen[-1][1]

    def test_no_key_reaches_nothing_but_health(self):
        # many model servers check no key, and can pull and delete models: the proxy must not forward
        for method, path in (("GET", "/api/tags"), ("POST", "/api/generate"), ("POST", "/api/pull"),
                             ("DELETE", "/api/delete"), ("POST", "/v1/chat/completions/"), ("GET", "/slots"),
                             ("GET", "/props"), ("GET", "/"), ("GET", "/lora-adapters"), ("GET", "/v1/models")):
            for headers in ({"Authorization": ""}, {"Authorization": "Bearer wrong"}):
                st, _, _ = self.call(method, path, {} if method != "GET" else None, headers=headers)
                self.assertEqual(st, 401, (method, path))
        self.assertEqual(FakeLlama.seen, [])
        self.assertEqual(self.call("GET", "/health", headers={"Authorization": ""})[0], 200)

    def test_alias_becomes_base_model_with_adapter_on(self):
        st, _, _ = self.call("POST", "/v1/chat/completions", {"model": "qwen4-35b-a3b-unfiltered", "messages": []})
        self.assertEqual(st, 200)
        self.assertEqual(self.sent()["model"], "qwen4-35b-a3b")
        self.assertEqual(self.sent()["lora"], [{"id": 0, "scale": 1.0}])

    def test_base_name_turns_adapter_off(self):
        self.call("POST", "/v1/chat/completions", {"model": "qwen4-35b-a3b", "messages": []})
        self.assertEqual(self.sent(), {"model": "qwen4-35b-a3b", "messages": [], "lora": [{"id": 0, "scale": 0.0}]})

    def test_anthropic_api_refuses_names_that_need_an_adapter(self):
        # llama-server's /v1/messages ignores a per-request "lora", so the reply would silently be the base model
        st, _, body = self.call("POST", "/v1/messages", {"model": "qwen4-35b-a3b-unfiltered", "max_tokens": 5, "messages": []},
                                headers={"Authorization": "", "x-api-key": "k"})
        self.assertEqual(st, 400)
        err = json.loads(body)
        self.assertEqual((err["type"], err["error"]["type"]), ("error", "invalid_request_error"))
        self.assertIn("/v1/chat/completions", err["error"]["message"])
        self.assertEqual(FakeLlama.seen, [])

    def test_anthropic_api_takes_base_name_without_lora_field(self):
        self.call("POST", "/v1/messages", {"model": "qwen4-35b-a3b", "max_tokens": 5, "messages": []},
                  headers={"Authorization": "", "x-api-key": "k"})
        self.assertEqual(self.sent(), {"model": "qwen4-35b-a3b", "max_tokens": 5, "messages": []})

    def test_tool_reference_blocks_become_text(self):
        # Claude Code's ToolSearch returns tool_reference blocks; llama-server's chat template fails on them (500)
        msgs = [{"role": "user", "content": [{"type": "tool_result", "tool_use_id": "t1", "content": [
            {"type": "tool_reference", "tool_name": "WebFetch"}, {"type": "text", "text": "ok"}]}]}]
        self.call("POST", "/v1/messages", {"model": "qwen4-35b-a3b", "max_tokens": 5, "messages": msgs},
                  headers={"Authorization": "", "x-api-key": "k"})
        self.assertEqual(self.sent()["messages"][0]["content"][0]["content"],
                         [{"type": "text", "text": "Tool loaded: WebFetch"}, {"type": "text", "text": "ok"}])
        # the OpenAI API is left as it is
        self.call("POST", "/v1/chat/completions", {"model": "qwen4-35b-a3b", "messages": msgs})
        self.assertEqual(self.sent()["messages"][0]["content"][0]["content"][0]["type"], "tool_reference")

    def test_sanitize_documents_search_results_and_images(self):
        pdf = {"type": "document", "source": {"type": "base64", "media_type": "application/pdf", "data": "AAAA"}}
        txt = {"type": "document", "title": "Notes", "source": {"type": "text", "media_type": "text/plain", "data": "hello"}}
        sr = {"type": "search_result", "title": "T", "source": "http://x", "content": [{"type": "text", "text": "body"}]}
        url = {"type": "image", "source": {"type": "url", "url": "http://x/a.png"}}
        b64 = {"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": "AA"}}
        doc = {"messages": [{"role": "user", "content": [pdf, txt, url, b64,
                                                          {"type": "tool_result", "tool_use_id": "t", "content": [sr]}]}]}
        self.assertEqual(api_proxy.sanitize_anthropic(doc), 4)
        c = doc["messages"][0]["content"]
        self.assertIn("PDF document omitted", c[0]["text"])
        self.assertEqual(c[1], {"type": "text", "text": "Notes\nhello"})
        self.assertIn("Image omitted", c[2]["text"])
        self.assertEqual(c[3], b64)
        self.assertEqual(c[4]["content"], [{"type": "text", "text": "T\nhttp://x\nbody"}])

    def test_sanitize_text_and_dropped_blocks(self):
        doc = {"messages": [{"role": "assistant", "content": [
            {"type": "text"}, {"type": "server_tool_use", "id": "s"}, {"type": "redacted_thinking", "data": "x"},
            {"type": "web_search_tool_result", "content": []}, {"type": "mystery"},
            {"type": "tool_use", "id": "u", "name": "n", "input": {}}]}]}
        self.assertEqual(api_proxy.sanitize_anthropic(doc), 5)
        self.assertEqual(doc["messages"][0]["content"],
                         [{"type": "text", "text": ""}, {"type": "tool_use", "id": "u", "name": "n", "input": {}}])

    def test_sanitize_emptied_messages(self):
        doc = {"messages": [
            {"role": "system", "content": [{"type": "tool_addition", "x": 1}]},
            {"role": "assistant", "content": [{"type": "tool_use", "id": "u", "name": "n", "input": {}}]},
            {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "u",
                                          "content": [{"type": "mcp_tool_result"}]}, {"type": "container_upload"}]},
            {"role": "user", "content": [{"type": "web_fetch_tool_result"}]},
            {"role": "assistant", "content": []}, {"role": "user", "content": "hi"}]}
        api_proxy.sanitize_anthropic(doc)
        m = doc["messages"]
        self.assertEqual([x["role"] for x in m], ["assistant", "user", "user", "assistant", "user"])
        ph = [{"type": "text", "text": "(omitted)"}]
        self.assertEqual(m[1]["content"], [{"type": "tool_result", "tool_use_id": "u", "content": ph}])
        self.assertEqual(m[2]["content"], ph)
        self.assertEqual(m[3]["content"], [])
        self.assertEqual(m[4]["content"], "hi")

    def test_sanitize_effort(self):
        for given, want in (("medium", "high"), ("max", "xhigh"), ("high", "high"), ("low", "low"),
                            ("xhigh", "xhigh"), ("off", "off")):
            doc = {"output_config": {"effort": given, "format": 1}, "messages": []}
            api_proxy.sanitize_anthropic(doc)
            self.assertEqual(doc["output_config"]["effort"], want)
        doc = {"output_config": {"effort": "bogus"}, "messages": []}
        self.assertEqual(api_proxy.sanitize_anthropic(doc), 1)
        self.assertNotIn("output_config", doc)
        doc = {"output_config": {"effort": 5, "format": 1}}
        api_proxy.sanitize_anthropic(doc)
        self.assertEqual(doc["output_config"], {"format": 1})

    def test_sanitize_noop(self):
        doc = {"model": "m", "output_config": {"effort": "high"}, "messages": [
            {"role": "user", "content": "hi"},
            {"role": "assistant", "content": [{"type": "thinking", "thinking": "t"}, {"type": "text", "text": "a"},
                                              {"type": "tool_use", "id": "u", "name": "n", "input": {}}]},
            {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "u", "content": "ok"}]}]}
        before = json.dumps(doc)
        self.assertEqual(api_proxy.sanitize_anthropic(doc), 0)
        self.assertEqual(json.dumps(doc), before)
        self.assertEqual(api_proxy.sanitize_anthropic(None), 0)

    def test_anthropic_token_count_maps_name(self):
        self.call("POST", "/v1/messages/count_tokens", {"model": "qwen4-35b-a3b-unfiltered", "messages": []},
                  headers={"Authorization": "", "x-api-key": "k"})
        self.assertEqual(self.sent(), {"model": "qwen4-35b-a3b", "messages": []})

    def test_request_that_sets_lora_itself_keeps_it(self):
        mine = [{"id": 0, "scale": 0.4}]
        self.call("POST", "/v1/chat/completions", {"model": "qwen4-35b-a3b-unfiltered", "lora": mine, "messages": []})
        self.assertEqual(self.sent()["lora"], mine)

    def test_unknown_model_passes_through_untouched(self):
        self.call("POST", "/v1/chat/completions", {"model": "something-else", "messages": []})
        self.assertEqual(self.sent(), {"model": "something-else", "messages": []})

    def test_models_listing_includes_aliases(self):
        st, _, body = self.call("GET", "/v1/models")
        listing = json.loads(body)
        self.assertEqual(st, 200)
        self.assertEqual([m["id"] for m in listing["data"]], ["qwen4-35b-a3b", "qwen4-35b-a3b-unfiltered"])
        self.assertEqual([m["name"] for m in listing["models"]], ["qwen4-35b-a3b", "qwen4-35b-a3b-unfiltered"])

    def test_missing_key_is_still_refused_by_llama_server(self):
        st, _, body = self.call("GET", "/v1/models", headers={"Authorization": ""})
        self.assertEqual(st, 401)
        self.assertNotIn(b"unfiltered", body)
        st, _, _ = self.call("POST", "/v1/chat/completions", {"model": "qwen4-35b-a3b-unfiltered"}, headers={"Authorization": ""})
        self.assertEqual(st, 401)

    def test_streaming_passes_through(self):
        st, ctype, body = self.call("POST", "/v1/chat/completions", {"model": "qwen4-35b-a3b-unfiltered", "stream": True})
        self.assertEqual((st, ctype), (200, "text/event-stream"))
        self.assertEqual(body, b'data: {"c":"a"}\n\ndata: {"c":"b"}\n\ndata: [DONE]\n\n')

    def test_health_needs_no_key(self):
        self.assertEqual(self.call("GET", "/health", headers={"Authorization": ""})[0], 200)

    def test_upstream_down_is_502(self):
        dead = api_proxy.make_server("127.0.0.1", 0, {"upstream": "http://127.0.0.1:9", "models": MODELS})
        threading.Thread(target=dead.serve_forever, daemon=True).start()
        try:
            c = http.client.HTTPConnection(*dead.server_address, timeout=10)
            c.request("GET", "/v1/models")
            self.assertEqual(c.getresponse().status, 502)
            c.close()
        finally:
            dead.shutdown()
            dead.server_close()


if __name__ == "__main__":
    unittest.main()
