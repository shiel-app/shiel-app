"""Imported by every test module before any app module: config, secrets and runtime data go to a scratch folder.

The app reads ~/.config/shiel (webui.json, api-key, api-keys.json, imagegen.json, ...) at import time and writes
some of it later (account API keys, VAPID keys). Tests must never see or change that: a test that saw the real
webui.json could issue or revoke a real account's key. This points SHIEL_CONFIG_DIR and every per-file override at
an empty scratch folder with a dummy llama-server key, so the tests run the same on this Mac and on a bare CI runner.
SHIEL_DATA_DIR and SHIEL_JOBS_DIR point at scratch folders too, so no test opens the real chats in data/.
"""
import atexit
import os
import shutil
import sys
import tempfile

if "hostos" in sys.modules:   # too late: an app module already took its paths from the real config dir
    raise RuntimeError("import hermetic before any app module (hostos was imported first)")

DIR = tempfile.mkdtemp(prefix="shiel-tests-")
atexit.register(shutil.rmtree, DIR, True)
CONFIG_DIR = os.path.join(DIR, "config")
os.makedirs(CONFIG_DIR, mode=0o700)
os.environ.update({
    "SHIEL_CONFIG_DIR": CONFIG_DIR,
    "SHIEL_WEBUI_CONFIG": os.path.join(CONFIG_DIR, "webui.json"),
    "SHIEL_API_KEYS": os.path.join(CONFIG_DIR, "api-keys.json"),
    "SHIEL_API_PROXY_CONFIG": os.path.join(CONFIG_DIR, "api-proxy.json"),
    "SHIEL_TELEMETRY_DB": os.path.join(DIR, "telemetry.db"),
    # server.py opens its store (chats, settings, activity) and job folder at import time; without these
    # it would use the real data/ and jobs/ next to server.py
    "SHIEL_DATA_DIR": os.path.join(DIR, "data"),
    "SHIEL_JOBS_DIR": os.path.join(DIR, "jobs"),
    # Rewind's safety copies would otherwise land in the real home folder
    "SHIEL_REWIND_COPIES": os.path.join(DIR, "rewind-copies"),
})
for k in [k for k in os.environ if k.startswith("QWEN4_")] + ["SHIEL_GITHUB_TOKEN"]:
    os.environ.pop(k, None)   # names from before the rename, and a real token
with open(os.path.join(CONFIG_DIR, "api-key"), "w") as f:
    f.write("sk-test-not-a-real-key\n")
# No test may reach a real model server (on a dev machine llama-server listens on the default 8080):
# port 9 (discard) refuses at once. Tests that need a model start their own fake and set "upstream".
with open(os.path.join(CONFIG_DIR, "webui.json"), "w") as f:
    # obsidian_default off: tests keep profile text in settings and memories in the database unless they
    # turn the default vault on themselves (tests/test_profile_vault.py), so no test writes a vault by accident.
    f.write('{"upstream": "http://127.0.0.1:9", "obsidian_default": false}\n')
