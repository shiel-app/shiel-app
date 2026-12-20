"""Tests for code_bridge.py against a fake `qwen serve`.  Run:  venv/bin/python -m unittest discover tests"""
import json
import os
import sys
import tempfile
import threading
import time
import unittest
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import hermetic  # noqa: E402,F401  (first: a scratch config dir, never ~/.config/shiel)
from shiel.code import code_agents  # noqa: E402
from shiel.code import code_bridge as cb  # noqa: E402
from shiel.code import code_policy  # noqa: E402

TOKEN = "t0ken"
OPTS = [{"kind": "allow_always", "name": "Allow All Edits", "optionId": "proceed_always"},
        {"kind": "allow_once", "name": "Allow", "optionId": "proceed_once"},
        {"kind": "reject_once", "name": "Reject", "optionId": "cancel"}]


class Fake:
    """A scripted daemon: tests push envelopes; the SSE route streams them, honouring Last-Event-ID."""

    def __init__(self, project):
        self.project = project
        self.frames = []          # envelopes with "id"
        self.cond = threading.Condition()
        self.votes = []           # (rid, body, client_id)
        self.prompts = []
        self.connects = []        # Last-Event-ID of each SSE connect
        self.drop_after = None    # close the stream once after sending this id
        self.load_extra = {}
        self.deleted = []
        self.killed = []
        self.loads = 0
        self.uploads = []
        self.settings = []
        fake = self

        class H(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def _json(self, code, obj):
                b = json.dumps(obj).encode()
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(b)))
                self.end_headers()
                self.wfile.write(b)

            def _auth(self):
                if self.headers.get("Authorization") != f"Bearer {TOKEN}":
                    self._json(401, {"error": "token_required"})
                    return False
                return True

            def do_POST(self):
                if not self._auth():
                    return
                n = int(self.headers.get("Content-Length") or 0)
                raw = self.rfile.read(n)
                if self.path.startswith("/session/s1/attachments?"):
                    name = urllib.parse.parse_qs(urllib.parse.urlsplit(self.path).query)["name"][0]
                    fake.uploads.append((name, self.headers.get("Content-Type"), raw))
                    return self._json(201, {"type": "resource", "attachmentId": name,
                                            "mimeType": self.headers.get("Content-Type"), "size": len(raw)})
                body = json.loads(raw or b"{}")
                if self.path == "/session/s1/model":
                    fake.settings.append(("model", body.get("modelId")))
                    return self._json(200, {})
                if self.path == "/session/s1/config-option":
                    fake.settings.append((body.get("configId"), body.get("value")))
                    return self._json(200, {})
                if self.path == "/session":
                    return self._json(200, {"sessionId": "s1", "clientId": "c1", "workspaceCwd": fake.project,
                                            "seen": body})
                if self.path.startswith("/session/s1/permission/"):
                    fake.votes.append((self.path.rsplit("/", 1)[1], body, self.headers.get("X-Qwen-Client-Id")))
                    return self._json(200, {})
                if self.path == "/session/s1/prompt":
                    fake.prompts.append(body)
                    return self._json(202, {"promptId": "p1"})
                if self.path.startswith("/workspaces/") and self.path.endswith("/sessions/delete"):
                    fake.deleted.append((urllib.parse.unquote(self.path.split("/")[2]), body.get("sessionIds")))
                    ids = body.get("sessionIds") or []
                    return self._json(200, {"removed": [i for i in ids if i == "s1"],
                                            "notFound": [i for i in ids if i != "s1"], "errors": []})
                if self.path == "/session/s1/load":
                    fake.loads += 1
                    time.sleep(0.2)
                    return self._json(200, dict({"sessionId": "s1", "clientId": "c2"}, **fake.load_extra))
                self._json(404, {})

            def do_DELETE(self):
                if not self._auth():
                    return
                fake.killed.append(self.path)
                self._json(200, {})

            def do_GET(self):
                if not self._auth():
                    return
                if self.path != "/session/s1/events":
                    return self._json(404, {"error": "session_not_found"})
                last = int(self.headers.get("Last-Event-ID") or 0)
                fake.connects.append(last)
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.end_headers()
                try:
                    while True:
                        with fake.cond:
                            new = [f for f in fake.frames if f["id"] > last]
                            if not new:
                                fake.cond.wait(0.2)
                                continue
                        for f in new:
                            self.wfile.write(f"id: {f['id']}\nevent: {f['type']}\ndata: {json.dumps(f)}\n\n".encode())
                            self.wfile.flush()
                            last = f["id"]
                            if fake.drop_after == last:
                                fake.drop_after = None
                                return
                except (BrokenPipeError, ConnectionResetError):
                    return

        self.srv = ThreadingHTTPServer(("127.0.0.1", 0), H)
        self.srv.daemon_threads = True
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()
        self.base = f"http://127.0.0.1:{self.srv.server_address[1]}"

    def push(self, type_, data):
        with self.cond:
            env = {"id": len(self.frames) + 1, "v": 1, "type": type_, "data": data}
            self.frames.append(env)
            self.cond.notify_all()
        return env

    def perm(self, rid, tool_call):
        return self.push("permission_request", {"requestId": rid, "sessionId": "s1", "toolCall": tool_call,
                                                "options": OPTS})

    def close(self):
        self.srv.shutdown()


def qwen(fake):
    return code_agents.QwenAdapter(fake.base, TOKEN, retry=(0.05, 0.2))


def wait_for(pred, timeout=3.0):
    end = time.time() + timeout
    while time.time() < end:
        if pred():
            return True
        time.sleep(0.02)
    return False


def edit_call(path):
    return {"kind": "edit", "_meta": {"toolName": "write_file"}, "locations": [{"path": path}],
            "rawInput": {"file_path": path, "content": "x"}}


def shell_call(cmd):
    return {"kind": "execute", "_meta": {"toolName": "run_shell_command"}, "locations": [],
            "rawInput": {"command": cmd}, "title": cmd}


class Bridge(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.P = os.path.realpath(self.tmp.name)
        self.fake = Fake(self.P)
        self.installs = []
        self.hub = cb.Hub(qwen(self.fake), on_install=lambda *a: self.installs.append(a))
        self.s = self.hub.open_new(self.P)

    def tearDown(self):
        self.hub.close_all()
        self.fake.close()
        self.tmp.cleanup()

    def types(self):
        return [f["type"] for f in self.s.frames]

    def test_new_session_is_separate_thread(self):
        self.assertEqual(self.s.id, "s1")
        self.assertEqual(self.hub.adapter()._st("s1").client_id, "c1")
        self.assertEqual(self.s.agent, "qwen")
        self.assertEqual(self.s.project, self.P)

    def test_votes_without_browser(self):
        self.fake.perm("r1", edit_call(self.P + "/a.txt"))
        self.assertTrue(wait_for(lambda: self.fake.votes))
        rid, body, client = self.fake.votes[0]
        self.assertEqual(rid, "r1")
        self.assertEqual(body, {"outcome": {"outcome": "selected", "optionId": "proceed_once"}})
        self.assertEqual(client, "c1")
        self.assertTrue(wait_for(lambda: "auto_approved" in self.types()))
        self.assertNotIn("r1", self.s.pending)

    def test_command_waits_for_answer(self):
        self.fake.perm("r2", shell_call("python3 hello.py"))
        self.fake.perm("r3", shell_call("rm -rf build"))
        self.assertTrue(wait_for(lambda: len(self.s.pending) == 2))
        time.sleep(0.2)
        self.assertEqual(self.fake.votes, [])
        self.assertTrue(self.hub.answer("s1", "r2", True, "me@x"))
        self.assertTrue(self.hub.answer("s1", "r3", False, "me@x"))
        self.assertEqual([(v[0], v[1]["outcome"]["optionId"]) for v in self.fake.votes],
                         [("r2", "proceed_once"), ("r3", "cancel")])
        self.assertFalse(self.hub.answer("s1", "nope", True, "me@x"))

    def test_outside_edit_waits(self):
        self.fake.perm("r4", edit_call("/tmp/elsewhere.txt"))
        self.assertTrue(wait_for(lambda: "r4" in self.s.pending))
        time.sleep(0.2)
        self.assertEqual(self.fake.votes, [])

    def test_pending_card_replayed(self):
        self.fake.perm("r5", shell_call("ls"))
        self.assertTrue(wait_for(lambda: "r5" in self.s.pending))
        frames = self.s.since(0)
        self.assertIn("permission", [f["type"] for f in frames])
        self.fake.push("permission_resolved", {"requestId": "r5", "outcome": {"outcome": "selected", "optionId": "cancel"}})
        self.assertTrue(wait_for(lambda: "r5" not in self.s.pending))

    def test_resubscribe_from_last_id(self):
        self.fake.drop_after = 3
        for i in range(6):
            self.fake.push("session_update", {"sessionId": "s1", "update": {"sessionUpdate": "tool_call_update",
                                                                             "toolCallId": f"t{i}"}})
        self.assertTrue(wait_for(lambda: len(self.s.frames) >= 6))
        time.sleep(0.2)
        ids = [f["id"] for f in self.s.frames if f["type"] == "tool"]
        self.assertEqual(ids, ["t0", "t1", "t2", "t3", "t4", "t5"])      # none lost, none twice
        self.assertEqual(self.fake.connects[:2], [0, 3])

    def test_install_logged(self):
        self.fake.perm("r6", shell_call("npm install foo"))
        self.assertTrue(wait_for(lambda: "r6" in self.s.pending))
        req = [f for f in self.s.frames if f["type"] == "permission"][0]
        self.assertEqual(req["install"], "foo")
        self.hub.answer("s1", "r6", True, "me@x")
        self.fake.push("permission_resolved", {"requestId": "r6", "outcome": {"outcome": "selected",
                                                                              "optionId": "proceed_once"}})
        self.assertTrue(wait_for(lambda: self.installs))
        self.assertEqual(self.installs[0], ("s1", "npm install foo", "foo", "allowed"))

    def test_frame_numbers_monotonic(self):
        for i in range(5):
            self.fake.push("session_update", {"update": {"sessionUpdate": "agent_message_chunk",
                                                         "content": {"type": "text", "text": "a"}}})
        self.assertTrue(wait_for(lambda: len(self.s.frames) >= 5))
        ns = [f["n"] for f in self.s.frames]
        self.assertEqual(ns, sorted(ns))
        self.assertEqual(len(set(ns)), len(ns))
        self.assertEqual([f["n"] for f in self.s.since(ns[2])], ns[3:])

    def test_prompt_marks_busy_until_turn_complete(self):
        self.assertFalse(self.s.busy)
        self.hub.prompt("s1", "hello")
        self.assertTrue(self.s.busy)
        self.fake.push("turn_complete", {"sessionId": "s1", "stopReason": "end_turn"})
        self.assertTrue(wait_for(lambda: not self.s.busy))

    def test_reload_continues_numbering_with_reset(self):
        self.fake.push("session_update", {"update": {"sessionUpdate": "tool_call_update", "toolCallId": "a"}})
        self.assertTrue(wait_for(lambda: self.s.n >= 1))
        old_n = self.s.n
        self.s.alive = False
        s2 = self.hub.open("s1", self.P)
        self.assertIsNot(s2, self.s)
        self.assertTrue(self.s.closed)
        self.assertEqual(s2.frames[0]["type"], "reset")
        self.assertGreater(s2.frames[0]["n"], old_n)

    def test_gone_session_ends(self):
        s = self.hub._start(self.hub.adapter(), "nope-session", self.P)
        self.assertTrue(wait_for(lambda: not s.alive))
        self.assertIn("session_end", [f["type"] for f in s.frames])

    def test_concurrent_open_loads_once(self):
        self.s.alive = False
        got = []
        ts = [threading.Thread(target=lambda: got.append(self.hub.open("s1", self.P))) for _ in range(2)]
        for t in ts:
            t.start()
        for t in ts:
            t.join()
        self.assertEqual(self.fake.loads, 1)
        self.assertIs(got[0], got[1])
        self.assertIs(self.hub.get("s1"), got[0])

    def test_malformed_frame_does_not_stop_follower(self):
        self.fake.push("permission_request", {"requestId": "bad", "toolCall": ["not", "a", "dict"], "options": OPTS})
        self.fake.push("session_update", ["also", "bad"])
        self.fake.perm("r7", shell_call("ls"))
        self.assertTrue(wait_for(lambda: "r7" in self.s.pending))

    def test_card_carries_real_diff(self):
        old = "".join(f"line {i}\n" for i in range(300))
        new = old.replace("line 250\n", "line 250 CHANGED\n")
        tc = {"kind": "edit", "_meta": {"toolName": "write_file"}, "locations": [{"path": "/tmp/x.txt"}],
              "rawInput": {"file_path": "/tmp/x.txt", "content": new},
              "content": [{"type": "diff", "path": "/tmp/x.txt", "oldText": old, "newText": new}]}
        self.fake.perm("r8", tc)
        self.assertTrue(wait_for(lambda: "r8" in self.s.pending))
        req = [f for f in self.s.frames if f["type"] == "permission"][-1]
        self.assertIn("+line 250 CHANGED", req["diff"])
        self.assertIn("-line 250", req["diff"])
        self.assertNotIn("line 10\n", req["diff"])

    def test_epoch_changes_on_new_copy(self):
        self.assertTrue(self.s.epoch)
        self.s.alive = False
        s2 = self.hub.open("s1", self.P)
        self.assertNotEqual(s2.epoch, self.s.epoch)

    def test_delete_session(self):
        self.assertTrue(self.hub.delete("s1", self.P))
        self.assertTrue(self.s.closed)
        self.assertIsNone(self.hub.get("s1"))
        self.assertEqual(self.fake.killed, ["/session/s1"])
        self.assertEqual(self.fake.deleted, [(self.P, ["s1"])])
        # never saved (no message sent yet): nothing to delete counts as deleted
        self.assertTrue(self.hub.delete("unsaved-1", self.P))

    def test_prompt(self):
        r = self.hub.prompt("s1", "hello")
        self.assertEqual(r.get("promptId"), "p1")
        self.assertEqual(self.fake.prompts, [{"prompt": [{"type": "text", "text": "hello"}]}])


class Settings(Bridge):
    """Permission mode, effort and the unfiltered switch, per session."""

    def test_new_session_tells_daemon_model_and_effort(self):
        self.assertEqual(self.fake.settings, [("model", "qwen4-35b-a3b"), ("reasoning_effort", "xhigh")])
        self.hub.prompt("s1", "hi")
        self.assertEqual(len(self.fake.settings), 2)   # nothing changed, nothing re-sent

    def test_prefs_saved_before_the_rename_still_apply(self):
        self.assertEqual(cb.clean_prefs(None, {"mode": "auto", "effort": "low", "uncensored": True}),
                         {"mode": "auto", "effort": "low", "unfiltered": True})
        self.assertEqual(cb.clean_prefs({"uncensored": True})["unfiltered"], True)

    def test_unfiltered_with_a_picked_model_uses_its_unfiltered_name(self):
        self.hub.unfiltered_of = lambda m: m + "-unfiltered" if m == "gemma" else None
        self.fake.settings.clear()
        self.hub.set_prefs("s1", {"model": "gemma", "unfiltered": True})
        self.assertIn(("model", "gemma-unfiltered"), self.fake.settings)
        self.fake.settings.clear()
        self.hub.set_prefs("s1", {"model": "other"})      # no adapters: the plain model
        self.assertIn(("model", "other"), self.fake.settings)
        self.fake.settings.clear()
        self.hub.set_prefs("s1", {"model": ""})           # none picked: the default Unfiltered name
        self.assertIn(("model", "qwen4-35b-a3b-unfiltered"), self.fake.settings)

    def test_unfiltered_switches_model_then_effort(self):
        self.fake.settings.clear()
        prefs = self.hub.set_prefs("s1", {"unfiltered": True, "effort": "low", "mode": "bogus"})
        self.assertEqual(prefs, {"mode": "manual", "effort": "low", "unfiltered": True})
        self.assertEqual(self.fake.settings, [("model", "qwen4-35b-a3b-unfiltered"), ("reasoning_effort", "low")])
        self.assertIn("prefs", self.types())

    def test_open_new_with_prefs(self):
        self.hub.close_all()
        s = self.hub.open_new(self.P, {"mode": "full", "effort": "none"})
        self.assertEqual(s.prefs["mode"], "full")
        self.assertIn(("reasoning_effort", "none"), self.fake.settings)

    def test_full_access_runs_commands(self):
        self.hub.set_prefs("s1", {"mode": "full"})
        self.fake.perm("r1", shell_call("npm install left-pad"))
        self.assertTrue(wait_for(lambda: self.fake.votes))
        self.assertEqual(self.fake.votes[0][1]["outcome"]["optionId"], "proceed_once")
        self.assertTrue(wait_for(lambda: any(f.get("mode") == "full" for f in self.s.frames if f["type"] == "auto_approved")))
        self.assertEqual(self.installs[0][2:], ("left-pad", "allowed"))

    def test_full_access_still_asks_outside(self):
        self.hub.set_prefs("s1", {"mode": "full"})
        self.fake.perm("r1", edit_call("/etc/hosts"))
        self.assertTrue(wait_for(lambda: "r1" in self.s.pending))
        self.assertEqual(self.fake.votes, [])

    def test_switching_mode_answers_waiting_requests(self):
        self.fake.perm("r1", shell_call("ls -la"))
        self.fake.perm("r2", shell_call("git push"))
        self.assertTrue(wait_for(lambda: len(self.s.pending) == 2))
        self.hub.set_prefs("s1", {"mode": "auto"})
        self.assertEqual([v[0] for v in self.fake.votes], ["r1"])
        self.hub.set_prefs("s1", {"mode": "full"})
        self.assertEqual([v[0] for v in self.fake.votes], ["r1", "r2"])

    def test_prefs_survive_a_new_copy(self):
        self.hub.set_prefs("s1", {"mode": "auto", "unfiltered": True})
        self.fake.settings.clear()
        s2 = self.hub._load("s1", self.P)
        self.assertEqual(s2.prefs["mode"], "auto")
        self.assertIn(("model", "qwen4-35b-a3b-unfiltered"), self.fake.settings)

    def test_attachments_go_with_the_prompt(self):
        ref = self.hub.attach("s1", b"hello", "text/plain", "notes.txt")
        self.assertEqual(ref["attachmentId"], "notes.txt")
        self.hub.prompt("s1", "read it", ["notes.txt"])
        self.assertEqual(self.fake.prompts[-1]["prompt"][1],
                         {"type": "resource", "attachmentId": "notes.txt", "mimeType": "text/plain", "size": 5})
        with self.assertRaises(RuntimeError):
            self.hub.prompt("s1", "x", ["never-uploaded.pdf"])
        self.hub.prompt("s1", "", ["notes.txt"])     # a file alone is a message too

    def test_ceiling_clamps_every_way_in(self):
        self.hub.ceiling = lambda sid: "auto"
        self.assertEqual(self.hub.set_prefs("s1", {"mode": "full"})["mode"], "auto")
        self.hub.prefs.put("s1", {"mode": "full"})          # saved before the cap
        self.assertEqual(self.hub._load("s1", self.P).prefs["mode"], "auto")
        self.hub.close_all()
        self.assertEqual(self.hub.open_new(self.P, {"mode": "full"}, ceiling="manual").prefs["mode"], "manual")
        self.assertEqual(cb.clean_prefs({"mode": "full"}, ceiling="auto")["mode"], "auto")
        self.assertEqual(cb.clean_prefs({"mode": "manual"}, ceiling="auto")["mode"], "manual")

    def test_clamped_session_does_not_run_commands_by_itself(self):
        self.hub.ceiling = lambda sid: "manual"
        self.hub.set_prefs("s1", {"mode": "full"})
        self.fake.perm("r1", shell_call("npm install left-pad"))
        self.assertTrue(wait_for(lambda: "r1" in self.s.pending))
        self.assertEqual(self.fake.votes, [])


class Reopen(unittest.TestCase):
    def test_open_seeds_history(self):
        with tempfile.TemporaryDirectory() as tmp:
            P = os.path.realpath(tmp)
            fake = Fake(P)
            def env(i, t, d):
                return {"id": i, "v": 1, "type": t, "data": d}
            fake.load_extra = {"lastEventId": 50, "compactedReplay": [
                env(2, "session_update", {"update": {"sessionUpdate": "user_message_chunk",
                                                     "content": {"type": "text", "text": "hi"}}}),
                env(12, "permission_request", {"requestId": "r9", "toolCall": shell_call("ls"), "options": OPTS}),
                env(9, "permission_resolved", {"requestId": "r9", "outcome": {"outcome": "selected", "optionId": "proceed_once"}}),
                env(13, "permission_request", {"requestId": "r11", "toolCall": edit_call(P + "/a.txt"), "options": OPTS}),
                env(14, "permission_resolved", {"requestId": "r11", "outcome": {"outcome": "selected", "optionId": "proceed_once"}}),
            ], "liveJournal": [
                env(49, "permission_request", {"requestId": "r10", "toolCall": shell_call("make"), "options": OPTS}),
            ]}
            hub = cb.Hub(qwen(fake))
            try:
                s = hub.open("s1", P)
                self.assertEqual(hub.adapter()._st("s1").client_id, "c2")
                self.assertIn({"type": "user_chunk", "text": "hi"}, [{k: f[k] for k in ("type", "text") if k in f} for f in s.frames])
                self.assertEqual(list(s.pending), ["r10"])
                autos = [f.get("rid") for f in s.frames if f["type"] == "auto_approved"]
                self.assertEqual(autos, ["r11"])
                self.assertTrue(wait_for(lambda: fake.connects))
                self.assertEqual(fake.connects[0], 50)
                time.sleep(0.2)
                self.assertEqual(fake.votes, [])
            finally:
                hub.close_all()
                fake.close()


class ActivityReports(unittest.TestCase):
    """What the bridge tells notify.py: waiting for an OK, working, finished (with the reply's text)."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.P = os.path.realpath(self.tmp.name)
        self.fake = Fake(self.P)
        self.reports = []
        self.hub = cb.Hub(qwen(self.fake), on_activity=lambda s, st, d: self.reports.append((st, (d or {}).get("text"))))
        self.s = self.hub.open_new(self.P)

    def tearDown(self):
        self.hub.close_all()
        self.fake.close()
        self.tmp.cleanup()

    def test_waiting_running_done(self):
        self.hub.prompt("s1", "hello")
        self.fake.perm("r1", shell_call("make test"))
        self.assertTrue(wait_for(lambda: ("waiting", "Wants to run: make test") in self.reports))
        self.hub.answer("s1", "r1", True, "me@x")
        self.fake.push("permission_resolved", {"requestId": "r1", "outcome": {"outcome": "selected", "optionId": "proceed_once"}})
        self.fake.push("session_update", {"update": {"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": "All "}}})
        self.fake.push("session_update", {"update": {"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": "tests pass."}}})
        self.fake.push("turn_complete", {"sessionId": "s1", "stopReason": "end_turn"})
        self.assertTrue(wait_for(lambda: self.reports and self.reports[-1][0] == "done"))
        self.assertEqual([r[0] for r in self.reports], ["running", "waiting", "running", "done"])
        self.assertEqual(self.reports[-1][1], "All tests pass.")

    def test_answer_from_the_page_clears_waiting(self):
        """Working again as soon as the page's answer is accepted, without waiting for the daemon."""
        self.hub.prompt("s1", "hello")
        self.fake.perm("r1", shell_call("make test"))
        self.assertTrue(wait_for(lambda: self.reports and self.reports[-1][0] == "waiting"))
        self.assertTrue(self.hub.answer("s1", "r1", True, "me@x"))
        self.assertEqual(self.reports[-1][0], "running")
        self.fake.push("permission_resolved", {"requestId": "r1", "outcome": {"outcome": "selected", "optionId": "proceed_once"}})
        time.sleep(0.15)
        self.assertEqual([r[0] for r in self.reports], ["running", "waiting", "running"])   # said once

    def test_mode_change_that_approves_clears_waiting(self):
        self.hub.prompt("s1", "hello")
        self.fake.perm("r1", shell_call("make test"))
        self.assertTrue(wait_for(lambda: self.reports and self.reports[-1][0] == "waiting"))
        self.hub.set_prefs("s1", {"mode": "full"})
        self.assertTrue(self.fake.votes)                     # full access approved it
        self.assertEqual(self.reports[-1][0], "running")

    def test_auto_approved_edits_do_not_wait(self):
        self.fake.perm("r2", edit_call(self.P + "/a.txt"))
        self.assertTrue(wait_for(lambda: self.fake.votes))
        time.sleep(0.1)
        self.assertNotIn("waiting", [r[0] for r in self.reports])

    def test_cancel_clears(self):
        self.hub.prompt("s1", "hello")
        self.fake.push("turn_cancelled", {"sessionId": "s1"})
        self.assertTrue(wait_for(lambda: self.reports[-1][0] is None))

    def test_history_is_not_reported_again(self):
        with tempfile.TemporaryDirectory() as tmp:
            P = os.path.realpath(tmp)
            fake = Fake(P)
            env = lambda i, t, d: {"id": i, "v": 1, "type": t, "data": d}  # noqa: E731
            fake.load_extra = {"lastEventId": 20, "compactedReplay": [
                env(2, "turn_complete", {"stopReason": "end_turn"}),
                env(5, "permission_request", {"requestId": "r7", "toolCall": shell_call("make"), "options": OPTS}),
            ]}
            got = []
            hub = cb.Hub(qwen(fake), on_activity=lambda s, st, d: got.append(st))
            try:
                hub.open("s1", P)
                self.assertEqual(got, ["waiting"])      # still waiting after a restart; the old turn isn't news
                hub.answer("s1", "r7", True, "me@x")    # the turn began before the restart: still working
                self.assertEqual(got, ["waiting", "running"])
            finally:
                hub.close_all()
                fake.close()


class Compaction(unittest.TestCase):
    def test_chunks_merge_without_losing_text(self):
        s = cb.Session("s", "/p", "qwen", cap=100)
        for i in range(300):
            s.add({"type": "message_chunk", "text": str(i % 10)})
        self.assertLessEqual(len(s.frames), 100)
        text = "".join(f["text"] for f in s.since(0))
        self.assertEqual(text, "".join(str(i % 10) for i in range(300)))
        ns = [f["n"] for f in s.frames]
        self.assertEqual(ns, sorted(ns))
        self.assertEqual(s.frames[-1]["n"], 300)

    def test_other_frames_trimmed_with_marker(self):
        s = cb.Session("s", "/p", "qwen", cap=100)
        for i in range(300):
            s.add({"type": "tool", "id": str(i), "status": "in_progress"})
        self.assertLessEqual(len(s.frames), 100)
        self.assertEqual(s.frames[0]["type"], "history_trimmed")
        self.assertEqual(s.frames[-1]["id"], "299")


class DaemonDown(unittest.TestCase):
    def test_closed_port_raises_quickly(self):
        d = code_agents.QwenHTTP("http://127.0.0.1:9", TOKEN)
        t = time.time()
        with self.assertRaises(cb.DaemonDown):
            d.call("GET", "/health")
        self.assertLess(time.time() - t, 5)


class FakeAgent:
    """Not Qwen: an in-memory adapter speaking only the interface in code_agents.py."""
    name, label = "fake", "Fake agent"
    capabilities = {"resume": False, "list": False, "delete": True, "models": False, "images": False, "options": {}}

    def __init__(self):
        self.q, self.cond = [], threading.Condition()
        self.prompts, self.answers, self.cancels = [], [], []

    def push(self, *frames):
        with self.cond:
            self.q.extend(frames)
            self.cond.notify_all()

    def open(self, project, prefs=None):
        return "fake-0001", project

    def load(self, sid, project):
        return [], project

    def prompt(self, sid, blocks):
        self.prompts.append((sid, blocks))
        return {}

    def cancel(self, sid):
        self.cancels.append(sid)
        return True

    def delete(self, sid, project):
        return True

    def answer(self, sid, rid, allow):
        self.answers.append((sid, rid, allow))
        return True

    def normalize(self, raw):
        return code_policy.Intent(kind="execute", command=raw.get("cmd"), title=raw.get("cmd"),
                                  install=code_policy.install_target(raw.get("cmd")))

    def events(self, sid, stopped):
        while not stopped():
            with self.cond:
                if not self.q:
                    self.cond.wait(0.05)
                    continue
                f = self.q.pop(0)
            yield f
            if f["type"] == "session_end":
                return


class AnyAgent(unittest.TestCase):
    """The Hub drives an agent only through the adapter interface: prompt -> tool -> permission -> answer -> turn_end."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.P = os.path.realpath(self.tmp.name)
        self.agent = FakeAgent()
        self.reports, self.installs = [], []
        self.hub = cb.Hub({"fake": self.agent}, on_install=lambda *a: self.installs.append(a),
                          on_activity=lambda s, st, d: self.reports.append((st, (d or {}).get("text"))))

    def tearDown(self):
        self.hub.close_all()
        self.tmp.cleanup()

    def test_end_to_end(self):
        s = self.hub.open_new(self.P)
        self.assertEqual((s.id, s.agent), ("fake-0001", "fake"))
        self.hub.prompt(s.id, "build it")
        self.assertEqual(self.agent.prompts, [("fake-0001", [{"type": "text", "text": "build it"}])])
        intent = self.agent.normalize({"cmd": "make"})
        self.agent.push({"type": "message_chunk", "text": "Running make."},
                        {"type": "tool", "id": "t1", "kind": "execute", "title": "make", "command": "make", "status": "pending"},
                        {"type": "permission", "rid": "r1", "tool": {"type": "tool", "id": "t1", "kind": "execute"}, "intent": intent})
        self.assertTrue(wait_for(lambda: "r1" in s.pending))
        self.assertEqual(self.reports[-1], ("waiting", "Wants to run: make"))
        perm = [f for f in s.frames if f["type"] == "permission"][0]
        self.assertEqual(perm["intent"]["command"], "make")       # stored as plain data for the page
        self.assertEqual(self.agent.answers, [])                  # manual mode: a command asks
        self.assertTrue(self.hub.answer(s.id, "r1", True, "me@x"))
        self.assertEqual(self.agent.answers, [("fake-0001", "r1", True)])
        self.agent.push({"type": "resolved", "rid": "r1", "allowed": True},
                        {"type": "tool", "id": "t1", "status": "completed", "content": [{"type": "text", "text": "ok"}]},
                        {"type": "message_chunk", "text": "Built."},
                        {"type": "turn_end", "reason": "complete", "stop_reason": "end_turn"})
        self.assertTrue(wait_for(lambda: not s.busy))
        self.assertEqual([r[0] for r in self.reports], ["running", "waiting", "running", "done"])
        self.assertEqual(self.reports[-1][1], "Running make.Built.")    # the reply since the prompt
        self.assertEqual([f["type"] for f in s.frames],
                         ["busy", "message_chunk", "tool", "permission", "answered", "resolved", "tool", "message_chunk", "turn_end"])
        self.assertFalse(self.hub.answer(s.id, "r1", True, "me@x"))   # once only

    def test_mode_and_capabilities(self):
        s = self.hub.open_new(self.P, {"mode": "auto", "effort": "low", "unfiltered": True})
        self.assertEqual(s.applied, {})          # no models or options: nothing sent
        self.agent.push({"type": "permission", "rid": "r2", "intent": self.agent.normalize({"cmd": "npm install x"})},
                        {"type": "permission", "rid": "r3", "intent": self.agent.normalize({"cmd": "ls"})})
        self.assertTrue(wait_for(lambda: ("fake-0001", "r3", True) in self.agent.answers))
        self.assertEqual(list(s.pending), ["r2"])                 # installs still ask in auto
        self.agent.push({"type": "resolved", "rid": "r2", "allowed": False})
        self.assertTrue(wait_for(lambda: self.installs))
        self.assertEqual(self.installs, [("fake-0001", "npm install x", "x", "rejected")])
        self.assertTrue(self.hub.cancel(s.id))
        self.agent.push({"type": "session_end"})
        self.assertTrue(wait_for(lambda: not s.alive))
        with self.assertRaises(RuntimeError):
            self.hub.open_new(self.P, agent="qwen")               # not set up in this hub


class QwenFrames(unittest.TestCase):
    """What the Qwen adapter makes of qwen serve's envelopes."""

    def conv(self, *envs):
        a = code_agents.QwenAdapter("http://127.0.0.1:9", TOKEN)
        live = a._begin("s1", "c1")
        return [f for e in envs for f in a._convert(live, e)]

    def test_resolved_says_allowed(self):
        req = {"type": "permission_request", "data": {"requestId": "r", "toolCall": shell_call("ls"), "options": OPTS}}
        res = lambda opt: {"type": "permission_resolved", "data": {"requestId": "r", "outcome": {"optionId": opt}}}  # noqa: E731
        self.assertEqual(self.conv(req, res("proceed_once"))[-1], {"type": "resolved", "rid": "r", "allowed": True})
        self.assertEqual(self.conv(req, res("cancel"))[-1]["allowed"], False)
        self.assertEqual(self.conv(res("proceed_always"))[-1]["allowed"], True)   # options not seen: by the id
        self.assertEqual(self.conv(res(None))[-1]["allowed"], False)

    def test_qwen_question_tool_is_a_user_question_and_returns_answers(self):
        raw = {"questions": [{"question": "Which package manager?", "header": "Package manager",
                              "options": [{"label": "Bun", "description": "Fast"}, {"label": "npm"}]}]}
        tc = {"kind": "other", "title": "ask_user_question", "rawInput": raw,
              "_meta": {"toolName": "ask_user_question"}}
        intent = code_agents.normalize_qwen(tc)
        self.assertEqual(intent.questions[0]["question"], "Which package manager?")

        class Http:
            def __init__(self): self.calls = []
            def call(self, *args, **kwargs): self.calls.append((args, kwargs)); return 200, {}

        a = code_agents.QwenAdapter("http://127.0.0.1:9", TOKEN)
        a.http = Http()
        live = a._begin("s1", "c1")
        live.options["r1"] = OPTS
        live.requests["r1"] = {"toolCall": tc}
        self.assertTrue(a.answer("s1", "r1", True, answers={"Which package manager?": "Bun"}))
        body = a.http.calls[0][0][2]
        self.assertEqual(body["updatedInput"]["answers"], {"0": "Bun"})
        self.assertEqual(body["outcome"]["optionId"], "proceed_once")

    def test_tool_frames(self):
        up = {"sessionUpdate": "tool_call_update", "toolCallId": "t", "kind": "execute", "title": "ls",
              "rawInput": {"command": "ls", "description": "list"},
              "content": [{"type": "content", "content": {"type": "text", "text": "a\nb"}}, {"type": "terminal", "terminalId": "x"}],
              "_meta": {"toolName": "run_shell_command", "toolLifecycle": {"phase": "ended", "executionStatus": "error"}}}
        f = self.conv({"type": "session_update", "data": {"update": up}})[0]
        self.assertEqual(f, {"type": "tool", "id": "t", "kind": "execute", "title": "ls", "name": "run_shell_command",
                             "command": "ls", "description": "list", "content": [{"type": "text", "text": "a\nb"}],
                             "status": "failed"})
        e = self.conv({"type": "session_update", "data": {"update": dict(edit_call("/p/a.txt"), sessionUpdate="tool_call", toolCallId="e", status="in_progress")}})[0]
        self.assertEqual((e["path"], e["locations"], e["status"]), ("/p/a.txt", [{"path": "/p/a.txt", "line": None}], "in_progress"))

    def test_turns_and_chunks(self):
        got = self.conv({"type": "turn_error", "data": {"error": {"message": "boom"}}},
                        {"type": "turn_complete", "data": {"stopReason": "max_tokens"}},
                        {"type": "pending_prompt_started", "data": {}}, {"type": "session_died", "data": {}},
                        {"type": "session_update", "data": {"update": {"sessionUpdate": "user_message_chunk",
                                                                       "content": {"type": "image", "mimeType": "image/png", "attachmentId": "p.png"}}}},
                        {"type": "session_update", "data": {"update": {"sessionUpdate": "available_commands_update"}}},
                        {"type": "client_joined", "data": {}})
        self.assertEqual(got, [{"type": "turn_end", "reason": "error", "error": "boom"},
                               {"type": "turn_end", "reason": "complete", "stop_reason": "max_tokens"},
                               {"type": "turn_start"}, {"type": "session_end"},
                               {"type": "user_chunk", "text": "", "file": {"name": "p.png", "image": True}}])


    def test_a_background_turn_cancelled_by_a_new_prompt_does_not_end_it(self):
        """A finished background task starts a turn of the daemon's own; sending a message cancels it, and its
        turn_complete arrives after the message's. It ended the reply: no working indicator, Stop or Rewind guard."""
        bg = "s1########notification-1"

        def said(pid, text, n):
            return {"type": "session_update", "id": n, "promptId": pid,
                    "data": {"update": {"sessionUpdate": "user_message_chunk", "content": {"type": "text", "text": text}}}}

        def done(pid, reason, n, background=False):
            data = {"stopReason": reason, "promptId": pid}
            if background:
                data["backgroundTurn"] = {"turnId": pid}
            return {"type": "turn_complete", "id": n, "promptId": pid, "data": data}

        def ends(*envs):
            return [f["stop_reason"] for f in self.conv(*envs) if f["type"] == "turn_end"]

        self.assertEqual(ends(said("p1", "go", 1), done(bg, "cancelled", 2, True), done("p1", "end_turn", 3)), ["end_turn"])
        # With no message waiting, its end still counts (it may have marked the session busy by asking for approval).
        self.assertEqual(ends(said("p1", "go", 1), done("p1", "end_turn", 2), done(bg, "end_turn", 3, True)),
                         ["end_turn", "end_turn"])


if __name__ == "__main__":
    unittest.main()
