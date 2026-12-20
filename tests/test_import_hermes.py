"""The Hermes Agent reader on fixtures built from hermes-agent's own schema (tests/hermes_fixture.py):
compression chains merged, tool calls folded into steps, undone rows as earlier versions, bundled
skills skipped, secrets never read, the session export and older schemas understood, and scheduled
prompts brought in as routine suggestions (switched off, waiting for OK) while scripts stay out."""
import copy
import json
import os
import shutil
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import hermes_fixture as hf  # noqa: E402
import hermetic  # noqa: E402,F401  (first: a scratch config dir, never ~/.config/shiel)
from shiel.chat import routines  # noqa: E402
from shiel.chat import store  # noqa: E402
from shiel.importers import import_hermes as ih  # noqa: E402
from shiel.importers import importer  # noqa: E402
from shiel.mcp import connectors  # noqa: E402

ME = "sam@example.com"


class Reader(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.dir = tempfile.mkdtemp()
        cls.home = hf.make_home(os.path.join(cls.dir, "home"))
        cls.b = ih.read(cls.home)
        cls.chats = {c["id"]: c for c in cls.b["chats"]}

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.dir, True)

    def test_compression_chain_is_one_chat(self):
        c = self.chats["s1"]
        self.assertEqual(c["ids"], ["s1", "s2"])
        self.assertNotIn("s2", self.chats)
        texts = [m.get("text") or m.get("content") for m in c["messages"]]
        self.assertFalse(any("Summary of the earlier" in t for t in texts), "the model's summary row is left out")
        self.assertEqual(sum(1 for t in texts if t.startswith("Yes, Pena Palace")), 1, "the kept tail isn't repeated")
        self.assertEqual(c["messages"][-2]["text"], "What will the weather be like?")
        self.assertEqual(c["title"], "Trip to Lisbon")
        self.assertEqual(c["created"], int(hf.T0 * 1000))

    def test_tool_calls_folded_into_steps(self):
        last = self.chats["s1"]["messages"][-1]
        self.assertEqual(last["role"], "assistant")
        self.assertEqual(last["content"], "Let me check.\n\nExpect sunny days around 22°C. Pack a light jacket for the evenings.")
        self.assertEqual(last["reasoning"], "Search result says 22C.")
        steps = last["steps"]
        self.assertEqual([(s["name"], s["ok"]) for s in steps], [("web_search", True), ("terminal", False)])
        self.assertEqual(steps[0]["args"], {"query": "Lisbon weather May"})
        self.assertIn("22C", steps[0]["output"])

    def test_undone_rows_become_earlier_versions_and_archived_rows_show(self):
        msgs = self.chats["s3"]["messages"]
        self.assertEqual([m["role"] for m in msgs], ["user", "assistant", "user", "assistant"])
        self.assertEqual(msgs[0]["text"], "How long should sourdough proof?", "compaction-archived rows are shown")
        retry = msgs[2]
        self.assertEqual(len(retry["alts"]), 1)
        self.assertEqual(retry["alts"][0]["tail"][0]["content"], "Old answer: about 8 hours.")
        self.assertEqual(msgs[3]["content"], "12 to 16 hours in the fridge works well.")
        self.assertTrue(self.chats["s3"]["pinned"])

    def test_branch_helper_empty(self):
        self.assertEqual(self.chats["s4"]["title"], "Sourdough (branch)")
        self.assertEqual(self.chats["s4"]["branch_of"], "s3")
        self.assertNotIn("s5", self.chats)
        self.assertNotIn("s7", self.chats)
        names = " ".join(s["name"] for s in self.b["skipped"])
        self.assertIn("helper run", names)
        self.assertIn("empty session", names)

    def test_picture_becomes_attachment(self):
        u = self.chats["s6"]["messages"][0]
        self.assertEqual(u["text"], "What is in this picture?")
        att = self.b["attachments"][u["files"][0]]
        self.assertNotIn("data", att)
        with open(att["path"], "rb") as f:
            self.assertEqual(f.read(), hf.PNG)

    def test_profiles_memories(self):
        self.assertEqual([p["id"] for p in self.b["profiles"]], ["default", "coder"])
        self.assertEqual(self.chats["c1"]["profile"], "coder")
        texts = [m["text"] for m in self.b["memories"]]
        self.assertIn("User's name is Sam", texts)
        self.assertIn(hf.LONG_NOTE, texts)
        self.assertIn("Codes in Rust", texts)

    def test_skills_bundled_skipped_hub_flagged_code_left_out(self):
        k = {s["name"]: s for s in self.b["skills"]}
        self.assertEqual(sorted(k), ["hub-skill", "my-notes"])
        self.assertEqual(k["hub-skill"]["hub"]["identifier"], "someone/skills/hub-skill")
        self.assertNotIn("hub", k["my-notes"])
        self.assertEqual(list(k["my-notes"]["files"]), ["references/guide.md"])
        names = " ".join(s["name"] for s in self.b["skipped"])
        self.assertIn("built-in Hermes skill", names)
        self.assertIn("scripts/run.py", names)

    def test_servers_without_secrets_and_other_things_listed(self):
        dump = json.dumps(self.b, default=str)
        self.assertNotIn(hf.SECRET, dump)
        self.assertNotIn(hf.HEADER_SECRET, dump)
        s = {x["name"]: x for x in self.b["servers"]}
        self.assertEqual(s["github"]["needs"], ["GITHUB_PERSONAL_ACCESS_TOKEN"])
        self.assertEqual(s["github"]["args"], ["-y", "@modelcontextprotocol/server-github"])
        self.assertEqual(s["tracker"]["needs"], ["Authorization"])
        self.assertEqual(s["tracker"]["transport"], "sse")
        self.assertTrue(s["notion"]["oauth"])
        kinds = {x["kind"] for x in self.b["skipped"]}
        self.assertTrue({"scheduled", "command", "profile"} <= kinds)
        self.assertIn("Backup notes", " ".join(x["name"] for x in self.b["skipped"]))

    def test_zip_through_the_core(self):
        z = hf.make_zip(os.path.join(self.dir, "h.zip"), self.home)
        out = os.path.join(self.dir, "unz")
        st = importer.unpack(z, out, ih.wanted)
        self.assertTrue(os.path.isfile(os.path.join(out, ".hermes", "state.db")))
        self.assertGreater(st["files"], 5)
        b = ih.read(out)
        self.assertEqual(sorted(c["id"] for c in b["chats"]), sorted(self.chats))


class CronReader(unittest.TestCase):
    """cron/jobs.json -> the bundle's "routines" (scheduled prompts) and "skipped" (code, finished)."""

    @classmethod
    def setUpClass(cls):
        cls.dir = tempfile.mkdtemp()
        cls.b = ih.read(hf.make_home(os.path.join(cls.dir, "home")))
        cls.r = {r["id"]: r for r in cls.b["routines"]}

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.dir, True)

    def test_which_jobs_become_routines(self):
        self.assertEqual(sorted(self.r), sorted(["j1", "j2", "j3", "j4", "j5", "j6", "j7", "j10", "j11", "j13",
                                                 "coder:k1"]))
        skipped = {s["name"]: s["reason"] for s in self.b["skipped"] if s["kind"] == "scheduled"}
        self.assertEqual(sorted(skipped), ["Backup notes", "Disk check", "Finished countdown"])
        self.assertIn("never imports executable code", skipped["Backup notes"])
        self.assertIn("never imports executable code", skipped["Disk check"])
        self.assertEqual(skipped["Finished countdown"], "It had finished in Hermes.")

    def test_schedules_map(self):
        s = {k: r["schedule"] for k, r in self.r.items()}
        self.assertEqual(s["j1"], {"repeat": "daily", "time": "08:00"}, "a plain-string cron")
        self.assertEqual(s["j2"], {"repeat": "weekly", "days": ["mon", "tue", "wed", "thu", "fri"], "time": "07:30",
                                   "every": 1, "ends": {"after": 7}}, "times - completed runs left")
        self.assertEqual(s["j3"], {"repeat": "hourly", "every": 2, "from": "01:15"}, "lined up with next_run_at")
        self.assertEqual(s["j4"], {"repeat": "daily", "time": "21:45"}, "1440 minutes: daily at next_run_at's time")
        self.assertEqual(s["j5"], {"repeat": "once", "date": "2099-01-02", "time": "09:30"})
        self.assertEqual(s["j10"], {"repeat": "monthly", "day": 1, "time": "09:00"})
        self.assertEqual(s["j11"], {"repeat": "hourly", "every": 3}, "`every 3h`")
        self.assertEqual(s["coder:k1"], {"repeat": "weekly", "days": ["mon", "thu"], "time": "10:00", "every": 1})
        for k, sched in s.items():
            if sched:
                self.assertEqual(routines.validate(sched, "routine")[0], sched, k)

    def test_unsupported_times_get_a_note(self):
        for k, shown in (("j6", "once at 2020-01-01 09:00"), ("j7", "*/15 * * * *"), ("j13", "every 30m")):
            self.assertIsNone(self.r[k]["schedule"], k)
            self.assertEqual(self.r[k]["note"], f"Hermes ran this on a schedule Shiel doesn't have (`{shown}`). "
                                                "Choose a time")
        self.assertNotIn("note", self.r["j1"])

    def test_fields_zone_title_and_dropped_settings(self):
        j2 = self.r["j2"]
        self.assertFalse(j2["enabled_in_source"])
        self.assertTrue(self.r["j1"]["enabled_in_source"])
        self.assertEqual(j2["tz"], "Europe/London")
        self.assertNotIn("tz", self.r["j1"])
        self.assertEqual(j2["profile"], "default")
        self.assertEqual(self.r["coder:k1"]["profile"], "coder")
        self.assertEqual(j2["prompt"], "What's in the news today?")
        self.assertTrue(self.r["j3"]["name"].startswith("Check the build status"), "no name: the prompt's start")
        self.assertLessEqual(len(self.r["j3"]["name"]), 60)
        w = " ".join(j2["warnings"])
        for bit in ("telegram", "skills", "model", "tools", "reasoning"):
            self.assertIn(bit, w)
        self.assertNotIn("123456789", json.dumps(self.b["routines"]), "no chat ids from deliver/origin")
        self.assertNotIn("llm.example.com", json.dumps(self.b["routines"]))
        self.assertEqual(self.r["j1"]["warnings"], [])

    def test_cron_forms(self):
        f = ih._from_cron
        self.assertEqual(f("0 9 * * 0,6")["days"], ["sat", "sun"])
        self.assertEqual(f("0 9 * * 1-7"), {"repeat": "daily", "time": "09:00"})
        self.assertEqual(f("0 9 * * MON-FRI")["days"], ["mon", "tue", "wed", "thu", "fri"])
        self.assertEqual(f("0 9 * * 7")["days"], ["sun"])
        self.assertEqual(f("0 */4 * * *"), {"repeat": "hourly", "every": 4})
        for bad in ("*/15 * * * *", "0 9 * 1 *", "0 9 1 * 1", "0 9,17 * * *", "0 9-17 * * *", "0 9 * * 5-1", "nope"):
            self.assertIsNone(f(bad), bad)


class OtherShapes(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.dir, True)

    def test_sessions_export_jsonl(self):
        d = os.path.join(self.dir, "u")
        os.makedirs(d)
        hf.export_jsonl(os.path.join(d, "sessions.jsonl"))
        b = ih.read(d)
        self.assertEqual([c["title"] for c in b["chats"]], ["Exported chat", "Second chat question"])
        self.assertEqual(b["chats"][0]["messages"][1]["reasoning"], "Greet back.")

    def test_older_schema_without_newer_columns(self):
        d = os.path.join(self.dir, "old")
        os.makedirs(d)
        hf.make_state_db(os.path.join(d, "state.db"),
                         drop_columns=("active", "compacted", "_compressed_summary", "message_uid", "display_kind",
                                       "reasoning_content", "pinned", "archived", "hidden"))
        b = ih.read(d)
        self.assertIn("s1", {c["id"] for c in b["chats"]})

    def test_not_hermes(self):
        d = os.path.join(self.dir, "x")
        os.makedirs(d)
        open(os.path.join(d, "readme.txt"), "w").close()
        with self.assertRaises(importer.ImportProblem):
            ih.read(d)

    def test_cron_bare_list_and_config_zone(self):
        d = os.path.join(self.dir, "h")
        os.makedirs(os.path.join(d, "cron"))
        with open(os.path.join(d, "config.yaml"), "w") as f:
            f.write("timezone: America/New_York\n")
        with open(os.path.join(d, "cron", "jobs.json"), "w") as f:
            json.dump([{"id": "a", "prompt": "Weather?", "schedule": "0 7 * * *"},
                       {"id": "b", "prompt": "Rates?", "schedule": "0 7 * * *", "timezone": "Asia/Tokyo"}], f)
        b = ih.read(d)
        self.assertEqual({r["id"]: r.get("tz") for r in b["routines"]}, {"a": "America/New_York", "b": "Asia/Tokyo"})

    def test_yaml_subset(self):
        text = ("a: 1\nmcp_servers:\n  one:\n    command: uvx  # run\n    args: [\"x\", 'y, z']\n    env: {K: v}\n"
                "  two:\n    url: \"https://h/mcp\"\n    list:\n    - a\n    - b: 2\n      c: 3\n  three: {}\nnext: x\n")
        s = ih.yaml_section(text, "mcp_servers")
        self.assertEqual(s["one"], {"command": "uvx", "args": ["x", "y, z"], "env": {"K": "v"}})
        self.assertEqual(s["two"], {"url": "https://h/mcp", "list": ["a", {"b": 2, "c": 3}]})
        self.assertEqual(s["three"], {})
        self.assertEqual(ih.yaml_section("mcp_servers: {}\n", "mcp_servers"), {})
        self.assertIsNone(ih.yaml_section("other: 1\n", "mcp_servers"))


class RoutineImport(unittest.TestCase):
    """The writer: each routine is a flagged proposal of kind "routine", switched off until approved,
    and running the import again adds nothing."""

    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.dir, True)
        self.st = store.Store(os.path.join(self.dir, "data"))
        self.cx = connectors.Connectors(self.st, os.path.join(self.dir, "data"), {}, lambda e: False)
        self.b = ih.read(hf.make_home(os.path.join(self.dir, "home")))
        self.owner = store.owner_key(ME)

    def run_import(self, bundle=None, write=True, tz="Europe/Paris"):
        w = importer.Writer(self.st, self.cx, self.owner, ME, tz=tz)
        return w.run(copy.deepcopy(bundle or self.b), write=write)

    def routines(self):
        return {p["payload"]["source"]["id"]: p for p in self.st.list_proposals(self.owner) if p["kind"] == "routine"}

    def test_preview_then_import(self):
        pre = self.run_import(write=False)
        self.assertEqual(self.routines(), {}, "the preview writes nothing")
        self.assertEqual(pre["counts"]["routines"], {"new": 11})
        self.assertEqual(pre["summary"]["routines"], 11)
        items = {it["name"]: it for it in pre["items"]["routines"]}
        self.assertIn("Choose a time", items["Price watch"]["reason"])
        self.assertEqual(items["Weekday news"]["describe"], "Weekdays at 7:30, 7 times")
        self.assertEqual(len(items["Weekday news"]["warnings"]), 5)
        names = " ".join(s["name"] for s in pre["skipped"])
        self.assertIn("Backup notes", names)
        self.assertIn("Finished countdown", names)
        real = self.run_import()
        self.assertEqual(pre["counts"]["routines"], real["counts"]["routines"])
        got = self.routines()
        self.assertEqual(len(got), 11)
        self.assertTrue(all(p["flagged"] for p in got.values()))
        self.assertEqual(len([p for p in self.st.list_proposals(self.owner) if p["kind"] == "routine"]), 11)

    def test_payload_shape(self):
        self.run_import()
        got = self.routines()
        j2 = got["j2"]["payload"]
        self.assertEqual(set(j2), {"kind", "title", "text", "schedule", "tz", "mode", "web", "quiet_ok", "problems",
                                   "describe", "upcoming", "source", "enabled_in_source", "warnings", "dedupe"})
        self.assertEqual(j2["kind"], "routine")
        self.assertEqual(j2["title"], "Weekday news")
        self.assertEqual(j2["text"], "What's in the news today?")
        self.assertEqual(j2["schedule"]["days"], ["mon", "tue", "wed", "thu", "fri"])
        self.assertEqual(j2["tz"], "Europe/London", "the job's own zone wins")
        self.assertEqual((j2["mode"], j2["web"], j2["quiet_ok"]), ("balanced", True, True))
        self.assertEqual(j2["problems"], [])
        self.assertEqual(j2["describe"], routines.describe(j2["schedule"], "Europe/London"))
        self.assertEqual(j2["upcoming"], [])
        self.assertEqual(j2["source"], {"kind": "import", "from": "hermes", "id": "j2"})
        self.assertFalse(j2["enabled_in_source"])
        self.assertEqual(j2["dedupe"], "hermes:j2")
        self.assertEqual(len(j2["warnings"]), 5)
        j1 = got["j1"]["payload"]
        self.assertEqual(j1["tz"], "Europe/Paris", "no zone in the job: the importing page's")
        self.assertTrue(j1["enabled_in_source"])
        j7 = got["j7"]["payload"]
        self.assertIsNone(j7["schedule"])
        self.assertEqual(j7["describe"], "No time set")
        self.assertEqual(j7["problems"], ["Hermes ran this on a schedule Shiel doesn't have (`*/15 * * * *`). "
                                          "Choose a time"])
        self.assertEqual(got["j5"]["payload"]["schedule"]["repeat"], "once")
        self.assertIsNone(got["j6"]["payload"]["schedule"], "a once in the past needs a new time")
        self.assertEqual(got["coder:k1"]["payload"]["dedupe"], "hermes:coder:k1")
        self.assertNotIn("j8", got)
        self.assertNotIn("j9", got)
        self.assertNotIn("j12", got)

    def test_no_page_zone(self):
        self.run_import(tz=None)
        got = self.routines()
        self.assertIsNone(got["j1"]["payload"]["tz"])
        self.assertEqual(got["j2"]["payload"]["tz"], "Europe/London")
        self.run_import(tz="Not/AZone")   # an invalid one is ignored (and the rerun adds nothing)
        self.assertEqual(len(self.routines()), 11)

    def test_long_prompt_is_cut_with_a_warning(self):
        b = copy.deepcopy(self.b)
        b["routines"][0]["prompt"] = "x" * (routines.ROUTINE_TEXT_CHARS + 50)
        self.run_import(b)
        p = self.routines()["j1"]["payload"]
        self.assertEqual(len(p["text"]), routines.ROUTINE_TEXT_CHARS)
        self.assertIn("cut", p["warnings"][-1])

    def test_reimport_adds_nothing_and_leaves_decided_ones(self):
        self.run_import()
        before = self.routines()
        again = self.run_import()
        self.assertEqual(again["counts"]["routines"], {"unchanged": 11})
        self.assertEqual(self.routines().keys(), before.keys())
        # j1 turned down, j2 approved (stand-in for the routines approver), j3 still waiting
        self.st.dismiss_proposal(self.owner, before["j1"]["id"])
        with self.st.lock:
            self.st.db.execute("UPDATE proposals SET status='approved' WHERE id=?", (before["j2"]["id"],))
        b = copy.deepcopy(self.b)
        for r in b["routines"]:
            if r["id"] in ("j1", "j2", "j3"):
                r["prompt"] += " Keep it short."
        pre = self.run_import(b, write=False)
        third = self.run_import(b)
        self.assertEqual(pre["counts"]["routines"], third["counts"]["routines"])
        self.assertEqual(third["counts"]["routines"], {"deleted": 1, "kept": 1, "updated": 1, "unchanged": 8})
        rows = {p["payload"]["source"]["id"]: p for st in ("pending", "approved", "dismissed")
                for p in self.st.list_proposals(self.owner, status=st) if p["kind"] == "routine"}
        self.assertEqual(len(rows), 11, "no new proposals")
        self.assertEqual(rows["j3"]["id"], before["j3"]["id"])
        self.assertTrue(rows["j3"]["payload"]["text"].endswith("Keep it short."))
        self.assertTrue(rows["j3"]["flagged"])
        self.assertFalse(rows["j1"]["payload"]["text"].endswith("Keep it short."))
        self.assertFalse(rows["j2"]["payload"]["text"].endswith("Keep it short."))

    def test_page_zone_goes_through_the_job(self):
        import io
        import time
        z = hf.make_zip(os.path.join(self.dir, "h.zip"), os.path.join(self.dir, "home"))
        with open(z, "rb") as f:
            data = f.read()
        imp = importer.Importer(self.st, self.cx, os.path.join(self.dir, "data"), lambda e: False)

        def wait(j, state):
            for _ in range(200):
                if j.state != state:
                    break
                time.sleep(0.05)
        j = imp.from_upload(self.owner, ME, "hermes", "h.zip", io.BytesIO(data), len(data), tz="Asia/Tokyo")
        wait(j, "reading")
        self.assertEqual(j.state, "ready", j.error)
        self.assertEqual(j.preview["counts"]["routines"], {"new": 11})
        imp.start(self.owner, ME, j.id, tz="Europe/Paris")
        wait(j, "importing")
        self.assertEqual(j.state, "done", j.error)
        self.assertEqual(self.routines()["j1"]["payload"]["tz"], "Europe/Paris")
        with open(os.path.join(j.folder, "job.json")) as f:
            self.assertEqual(json.load(f)["tz"], "Europe/Paris")


if __name__ == "__main__":
    unittest.main()
