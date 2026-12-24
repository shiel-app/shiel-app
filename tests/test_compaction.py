"""Chat compaction (compaction.py + server glue): /compact, auto-compaction before a reply, and how a
stored summary is sent. Fake model server, no network.
Run:  venv/bin/python -m unittest discover tests"""
import copy
import json
import os
import shutil
import sys
import tempfile
import threading
import types
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import hermetic  # noqa: E402,F401  (first: a scratch config dir, never ~/.config/shiel)
import server  # noqa: E402
from shiel.chat import store  # noqa: E402
from shiel.mcp import connectors  # noqa: E402
from shiel.chat import compaction  # noqa: E402
from shiel.ops import telemetry as _telemetry  # noqa: E402
from test_tool_loop import FakeConn, text_reply  # noqa: E402

EMAIL = "me@x"


class Fake:
    def __init__(self, body):
        self.body, self.out = body, None

    def _json_body(self, *a):
        return self.body

    def _json(self, code, obj):
        self.out = (code, obj)


class Pure(unittest.TestCase):
    def test_command(self):
        self.assertEqual(compaction.command("/compact"), "")
        self.assertEqual(compaction.command("  /Compact keep the recipe  "), "keep the recipe")
        self.assertIsNone(compaction.command("/compactor"))
        self.assertIsNone(compaction.command("please /compact"))
        self.assertIsNone(compaction.command(None))

    def test_extract(self):
        self.assertEqual(compaction.extract("<analysis>x</analysis><summary>\nS\n</summary> tail"), "S")
        self.assertEqual(compaction.extract("<think>hm</think>plain"), "plain")
        self.assertEqual(compaction.extract("<summary>cut short"), "cut short")

    def test_threshold(self):
        self.assertEqual(compaction.threshold(1000, 0.5), 500)
        self.assertEqual(compaction.threshold(10 ** 6, 0.5), compaction.MAX_WINDOW // 2)
        self.assertIsNone(compaction.threshold(1000, False))
        self.assertIsNone(compaction.threshold(1000, 0))

    def test_pick_cut_keeps_newest_turns_that_fit(self):
        big, small = "x" * 36000, "y" * 360   # ~10K and ~100 tokens
        msgs = []
        for i, t in enumerate([big, big, small, small]):
            msgs += [{"id": f"u{i}", "role": "user", "text": t}, {"id": f"a{i}", "role": "assistant", "content": t}]
        msgs += [{"id": "u9", "role": "user", "text": "new"}, {"id": "a9", "role": "assistant", "content": ""}]
        idx = len(msgs) - 1
        # the two small turns fit in 20K, the big ones don't: cut after the second big turn
        self.assertEqual(msgs[compaction.pick_cut(msgs, idx)]["id"], "a1")
        # nothing fits: still summarize all but the message being answered
        self.assertEqual(msgs[compaction.pick_cut(msgs, idx, keep=0)]["id"], "a3")
        # everything before `start` is summarized already
        self.assertIsNone(compaction.pick_cut(msgs, idx, start=8))


class Server(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.owner = store.owner_key(EMAIL)
        self.st = store.Store(self.dir)
        self.runs = []
        FakeConn.script, FakeConn.bodies = [], []
        patches = [
            mock.patch.object(server, "STORE", self.st),
            mock.patch.object(server, "CONN", connectors.Connectors(self.st, self.dir, {}, lambda e: False)),
            mock.patch.object(server, "TELE", _telemetry.Telemetry(os.path.join(self.dir, "t.db"))),
            mock.patch.object(server.NOTIFY, "update", lambda *a, **k: None),
            mock.patch.object(server.Job, "save", lambda self: None),
            mock.patch.object(server.Job, "_notify", lambda *a: None),
            mock.patch.object(server.http.client, "HTTPConnection", FakeConn),
            # server.py's own name only: patching threading.Thread itself would also run the model registry's
            # background read inline, inside the lock that read waits for
            mock.patch.object(server, "threading", types.SimpleNamespace(**{**vars(threading), "Thread": self.capture})),
            mock.patch.object(server, "context_window", lambda: 4000),
            mock.patch.object(server, "lora_loaded", lambda: False),   # FakeConn scripts only chat replies
            mock.patch.dict(server.JOBS, clear=True),
        ]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)
        self.addCleanup(shutil.rmtree, self.dir, True)
        self.n = 0
        server.ensure_settings(self.owner)

    def capture(self, target=None, args=(), **k):
        test = self

        class T:
            def start(self):
                test.runs.append(args)
                target(*args)
        return T()

    def seed(self, cid, turns):
        msgs = []
        for i, (u, a) in enumerate(turns):
            msgs += [{"id": f"su{i}", "role": "user", "text": u}, {"id": f"sa{i}", "role": "assistant", "content": a}]
        self.st.put_chat(self.owner, {"id": cid, "messages": msgs}, 0)

    def send(self, cid, text, *replies):
        FakeConn.script += list(replies)
        doc = copy.deepcopy(self.st.get_chat(self.owner, cid))
        rev = doc.pop("rev", 0)
        doc.pop("compact", None)   # a page's copy may lack it: the server keeps its own
        self.n += 1
        doc["messages"] += [{"id": f"u{self.n}", "role": "user", "text": text},
                            {"id": f"a{self.n}", "role": "assistant", "content": "", "streaming": True}]
        h = Fake({"chat": doc, "rev": rev, "assistant_id": f"a{self.n}", "web": False})
        server.Handler._start(h, EMAIL, self.owner)
        self.assertEqual(h.out[0], 201, h.out)
        return self.st.get_chat(self.owner, cid)

    def test_manual_compact_then_next_reply_starts_from_summary(self):
        self.seed("chat-c", [("my cat is called Mochi", "Nice name."), ("she is 3", "Noted.")])
        doc = self.send("chat-c", "/compact keep the cat's name", text_reply("<summary>Cat: Mochi, age 3.</summary>"))
        req = FakeConn.bodies[-1]
        self.assertEqual(req["messages"][-1]["role"], "user")
        self.assertIn("keep in particular: keep the cat's name", req["messages"][-1]["content"])
        self.assertIn("my cat is called Mochi", json.dumps(req["messages"]))
        self.assertEqual(req["max_tokens"], compaction.SUMMARY_MAX_TOKENS)
        reply = doc["messages"][-1]
        self.assertIn("Compacted", reply["content"])
        self.assertEqual(reply["steps"][0]["name"], "compact_context")
        self.assertEqual(reply["steps"][0]["text"], "Cat: Mochi, age 3.")
        self.assertEqual(doc["compact"][0]["through"], reply["id"])
        self.assertEqual(len(FakeConn.bodies), 1)   # no reply round after /compact
        self.assertIsNone(doc.get("title") or None)

        self.send("chat-c", "how old is she?", text_reply("3"))
        msgs = FakeConn.bodies[-1]["messages"]
        self.assertEqual([m["role"] for m in msgs], ["system", "user"])
        self.assertIn("<conversation_summary>", msgs[1]["content"])
        self.assertIn("Cat: Mochi, age 3.", msgs[1]["content"])
        self.assertIn("how old is she?", msgs[1]["content"])
        self.assertNotIn("Nice name.", json.dumps(msgs))
        self.assertNotIn("/compact", json.dumps(msgs))

    def test_reply_starts_while_the_model_list_is_due(self):
        # over a minute into a full run the registry's next lookup starts a background read of the server's models
        listing = server.RUNTIME_REGISTRY._server_models
        with listing._lock:
            listing._due = 0.0
        self.st.put_chat(self.owner, {"id": "chat-d", "messages": []}, 0)
        doc = self.send("chat-d", "hi", text_reply("hello"))
        self.assertEqual(doc["messages"][-1]["content"], "hello")
        self.assertEqual(len(self.runs), 1)   # only the reply ran inline

    def test_compact_with_nothing_before(self):
        self.st.put_chat(self.owner, {"id": "chat-e", "messages": []}, 0)
        doc = self.send("chat-e", "/compact")
        self.assertEqual(FakeConn.bodies, [])
        self.assertIn("nothing to compact", doc["messages"][-1]["content"])
        self.assertNotIn("compact", doc)

    def test_auto_compact_keeps_recent_turns(self):
        # window 4000 tokens * 0.75: these turns (~1K tokens each) pass it
        long = "word " * 900
        self.seed("chat-c", [(long, long), (long, "short answer"), ("recent question", "recent answer")])
        with mock.patch.object(compaction, "KEEP_RECENT_TOKENS", 200), \
                mock.patch.object(compaction.pick_cut, "__defaults__", (0, 200)):
            doc = self.send("chat-c", "next", text_reply("<summary>S1</summary>"), text_reply("the answer"))
        summary_req, reply_req = FakeConn.bodies
        self.assertEqual(summary_req["tool_choice"] if "tools" in summary_req else "none", "none")
        msgs = reply_req["messages"]
        self.assertIn("S1", msgs[1]["content"])
        self.assertIn("recent question", msgs[1]["content"])        # kept verbatim, summary in front
        self.assertEqual(msgs[2]["content"], "recent answer")
        self.assertNotIn("short answer", json.dumps(msgs))
        self.assertEqual(doc["compact"][0]["through"], "sa1")
        self.assertTrue(doc["compact"][0]["auto"])
        self.assertEqual(doc["messages"][-1]["content"], "the answer")
        self.assertEqual(doc["messages"][-1]["steps"][0]["name"], "compact_context")

    def test_failed_auto_compact_still_replies(self):
        long = "word " * 900
        self.seed("chat-c", [(long, long), (long, long)])
        doc = self.send("chat-c", "next", text_reply(""), text_reply("the answer"))
        self.assertEqual(doc["messages"][-1]["content"], "the answer")
        self.assertFalse(doc["messages"][-1]["steps"][0]["ok"])
        self.assertNotIn("compact", doc)

    def test_summary_ignored_off_its_branch(self):
        self.seed("chat-c", [("a", "b"), ("c", "d")])
        self.st.update_chat(self.owner, "chat-c", lambda d: compaction.store(d, compaction.entry("sa0", "SUM", 1, 1, True)))
        chat = self.st.get_chat(self.owner, "chat-c")
        settings = server.ensure_settings(self.owner)
        out = server.build_messages(self.owner, chat, 4, settings, False)[0]
        self.assertIn("SUM", out[1]["content"])
        self.assertNotIn('"b"', json.dumps([m["content"] for m in out]))
        # regenerating the summarized reply itself: the summary doesn't apply
        out = server.build_messages(self.owner, chat, 1, settings, False)[0]
        self.assertNotIn("SUM", json.dumps(out))

    def test_panel_shows_summary(self):
        self.seed("chat-c", [("a", "b")])
        self.send("chat-c", "/compact", text_reply("<summary>SUM</summary>"))
        chat = self.st.get_chat(self.owner, "chat-c")
        settings = server.ensure_settings(self.owner)
        from shiel.chat import profiles
        d = server.chat_panel(self.owner, chat, profiles.for_chat(settings, chat), settings)
        self.assertEqual(d["compact"]["chars"], 3)
        self.assertIn("summary", [c["key"] for c in d["breakdown"]["categories"]])
        self.assertEqual(d["auto_compact_at"], 3000)


if __name__ == "__main__":
    unittest.main()
