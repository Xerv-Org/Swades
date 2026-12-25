import base64
import hashlib
import hmac
import json
import os
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from engine.api import EngineAPI
from engine.routines import RoutineError, RoutineScheduler, RoutineStore, next_cron_time, parse_cron
from engine.runner import RunManager
from engine.workspaces import WorkspaceStore
from tests.test_unified_engine import MOCK_MAIN, _jwt


class TestRoutines(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        cls.base = Path(cls.tmp.name)
        cls.mock_main = cls.base / "mock_main.py"
        cls.mock_main.write_text(MOCK_MAIN, encoding="utf-8")
        cls.old_env = os.environ.copy()
        os.environ["SWADES_API_TOKEN"] = "rt-tok-1"
        os.environ["SWADES_JWT_SECRET"] = "rt-jwt-1"
        os.environ["SWADES_ROUTINE_MIN_INTERVAL"] = "1"
        os.environ["SWADES_ROUTINE_TICK_SEC"] = "0.1"
        os.environ["SWADES_ENGINE_HOME"] = str(cls.base / "engine_home")
        os.environ["SWADES_WORKSPACES_DIR"] = str(cls.base / "workspaces")
        os.environ["SWADES_STATE_DIR"] = str(cls.base / "state")

        cls.store = WorkspaceStore(ROOT)
        cls.runner = RunManager(cls.store, main_script=cls.mock_main, plugin_dir=ROOT / "plugins")
        cls.routines = RoutineStore(cls.store, cls.runner)
        cls.scheduler = RoutineScheduler(cls.routines, tick_sec=0.1)
        cls.api = EngineAPI(cls.store, cls.runner, routines=cls.routines)

        api_ref = cls.api

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_OPTIONS(self):
                api_ref.handle(self, "OPTIONS", self.path)

            def do_GET(self):
                api_ref.handle(self, "GET", self.path)

            def do_POST(self):
                api_ref.handle(self, "POST", self.path)

            def do_PATCH(self):
                api_ref.handle(self, "PATCH", self.path)

            def do_DELETE(self):
                api_ref.handle(self, "DELETE", self.path)

        cls.srv = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        cls.port = cls.srv.server_address[1]
        threading.Thread(target=cls.srv.serve_forever, daemon=True).start()
        cls.scheduler.start()

    @classmethod
    def tearDownClass(cls):
        cls.scheduler.stop()
        cls.srv.shutdown()
        cls.srv.server_close()
        os.environ.clear()
        os.environ.update(cls.old_env)
        cls.tmp.cleanup()

    def _req(self, method, path, body=None, token="rt-tok-1", extra_headers=None, raw_bytes=None):
        headers = {}
        if token is not None:
            headers["Authorization"] = f"Bearer {token}"
        if extra_headers:
            headers.update(extra_headers)
        data = raw_bytes
        if data is None and body is not None:
            data = json.dumps(body).encode("utf-8")
            headers["Content-Type"] = "application/json"
        req = urllib.request.Request(f"http://127.0.0.1:{self.port}{path}", data=data, headers=headers, method=method)
        try:
            with urllib.request.urlopen(req, timeout=10) as r:
                return r.status, json.loads(r.read().decode("utf-8"))
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read().decode("utf-8"))

    def test_01_cron_parser_and_400(self):
        mins, hrs, doms, mons, dows = parse_cron("0,30 */6 1-5 * 7")
        self.assertEqual(mins, {0, 30})
        self.assertEqual(hrs, {0, 6, 12, 18})
        self.assertEqual(doms, {1, 2, 3, 4, 5})
        self.assertEqual(dows, {0})
        nxt = next_cron_time("*/15 * * * *", after_ts=1700000000)
        self.assertGreater(nxt, 1700000000)
        self._req("POST", "/v1/workspaces", {"id": "ws-cron"})
        c, e = self._req("POST", "/v1/workspaces/ws-cron/routines", {"id": "bad-cron", "trigger_type": "cron", "cron": "99 * * * *", "prompt": "hi"})
        self.assertEqual(c, 400)
        self.assertEqual(e["error"]["code"], "invalid_cron")

    def test_02_interval_scheduler_fires(self):
        self._req("POST", "/v1/workspaces", {"id": "ws-iv"})
        c, rt = self._req("POST", "/v1/workspaces/ws-iv/routines", {"id": "iv1", "trigger_type": "interval", "interval_sec": 1, "prompt": "ping"})
        self.assertEqual(c, 201)
        first_next = rt["next_run_at"]
        fired = None
        for _ in range(30):
            _, got = self._req("GET", "/v1/routines/iv1")
            if got.get("last_run_id"):
                fired = got
                break
            time.sleep(0.1)
        self.assertIsNotNone(fired)
        self.assertGreater(fired["next_run_at"], first_next)
        self._req("PATCH", "/v1/routines/iv1", {"enabled": False})

    def test_03_overlap_skip_when_busy(self):
        self._req("POST", "/v1/workspaces", {"id": "ws-busy"})
        _, run = self._req("POST", "/v1/workspaces/ws-busy/runs", {"prompt": "SLEEP"})
        self._req("POST", "/v1/workspaces/ws-busy/routines", {"id": "rt-busy", "trigger_type": "interval", "interval_sec": 60, "prompt": "ping"})
        ct, res = self._req("POST", "/v1/routines/rt-busy/trigger")
        self.assertEqual(ct, 200)
        self.assertTrue(res["skipped"])
        self.assertEqual(res["reason"], "skipped_busy")
        _, got = self._req("GET", "/v1/routines/rt-busy")
        self.assertEqual(got["last_status"], "skipped_busy")
        self._req("POST", f"/v1/runs/{run['id']}/cancel")

    def test_04_daily_cap_blocks_extra_runs(self):
        self._req("POST", "/v1/workspaces", {"id": "ws-cap"})
        self._req("POST", "/v1/workspaces/ws-cap/routines", {"id": "rt-cap", "trigger_type": "interval", "interval_sec": 60, "prompt": "ping", "max_runs_per_day": 1})
        c1, r1 = self._req("POST", "/v1/routines/rt-cap/trigger")
        self.assertEqual(c1, 202)
        for _ in range(40):
            _, rr = self._req("GET", f"/v1/runs/{r1['run_id']}")
            if rr["status"] == "done":
                break
            time.sleep(0.05)
        c2, r2 = self._req("POST", "/v1/routines/rt-cap/trigger")
        self.assertEqual(c2, 200)
        self.assertTrue(r2["skipped"])
        self.assertEqual(r2["reason"], "skipped_daily_cap")

    def test_05_webhook_hmac_and_redaction(self):
        self._req("POST", "/v1/workspaces", {"id": "ws-wh"})
        c, rt = self._req("POST", "/v1/workspaces/ws-wh/routines", {"id": "rt-wh", "trigger_type": "webhook", "prompt": "Handle {{payload}}"})
        self.assertEqual(c, 201)
        secret = rt.get("webhook_secret")
        self.assertTrue(secret)

        _, got = self._req("GET", "/v1/routines/rt-wh")
        self.assertNotIn("webhook_secret", got)
        _, lst = self._req("GET", "/v1/workspaces/ws-wh/routines")
        self.assertNotIn("webhook_secret", lst["routines"][0])

        body = b'{"event":"push","ref":"main"}'
        c_bad, _ = self._req("POST", "/v1/webhooks/default/rt-wh", token=None, extra_headers={"X-Swades-Signature": "sha256=deadbeef"}, raw_bytes=body)
        self.assertEqual(c_bad, 401)

        sig = "sha256=" + hmac.new(secret.encode("utf-8"), body, hashlib.sha256).hexdigest()
        c_ok, trig = self._req("POST", "/v1/webhooks/default/rt-wh", token=None, extra_headers={"X-Swades-Signature": sig}, raw_bytes=body)
        self.assertEqual(c_ok, 202)
        _, run = self._req("GET", f"/v1/runs/{trig['run_id']}")
        self.assertIn('"event":"push"', run["prompt"])

    def test_06_multi_tenant_isolation(self):
        ta = _jwt("owner_a", "rt-jwt-1")
        tb = _jwt("owner_b", "rt-jwt-1")
        self._req("POST", "/v1/workspaces", {"id": "ws-a"}, token=ta)
        self._req("POST", "/v1/workspaces/ws-a/routines", {"id": "rt-a", "trigger_type": "interval", "interval_sec": 60, "prompt": "hi"}, token=ta)
        c_get, _ = self._req("GET", "/v1/routines/rt-a", token=tb)
        c_trig, _ = self._req("POST", "/v1/routines/rt-a/trigger", token=tb)
        c_del, _ = self._req("DELETE", "/v1/routines/rt-a", token=tb)
        self.assertEqual((c_get, c_trig, c_del), (404, 404, 404))

    def test_07_restart_advances_next_run_without_replay(self):
        self._req("POST", "/v1/workspaces", {"id": "ws-rst"})
        self._req("POST", "/v1/workspaces/ws-rst/routines", {"id": "rt-rst", "trigger_type": "interval", "interval_sec": 60, "prompt": "hi"})
        p = self.routines._reg_path("default")
        reg = json.loads(p.read_text(encoding="utf-8"))
        reg["rt-rst"]["next_run_at"] = time.time() - 3600
        p.write_text(json.dumps(reg), encoding="utf-8")

        self.routines.reset_schedules_on_boot()
        got = self.routines.get("default", "rt-rst")
        self.assertGreater(got["next_run_at"], time.time())
        self.assertEqual(got["last_run_id"], "")

    def _wait_run(self, rid, token="rt-tok-1", timeout=5.0):
        deadline = time.time() + timeout
        while time.time() < deadline:
            _, r = self._req("GET", f"/v1/runs/{rid}", token=token)
            if r.get("status") in ("done", "error", "cancelled", "rejected"):
                return r
            time.sleep(0.05)
        self.fail(f"run {rid} did not finish in {timeout}s")

    def test_08_once_fires_and_auto_disables(self):
        self._req("POST", "/v1/workspaces", {"id": "ws-once"})
        c, rt = self._req("POST", "/v1/workspaces/ws-once/routines", {"id": "rt-once", "trigger_mode": "once", "delay_seconds": 1, "prompt": "say hi"})
        self.assertEqual(c, 201)
        self.assertTrue(rt["enabled"])
        reg = json.loads(self.routines._reg_path("default").read_text(encoding="utf-8"))
        reg["rt-once"]["next_run_at"] = time.time() - 1
        self.routines._reg_path("default").write_text(json.dumps(reg), encoding="utf-8")
        self.scheduler.tick()
        got = self.routines.get("default", "rt-once")
        self.assertFalse(got["enabled"])
        self.assertEqual(got["last_status"], "completed")
        self.assertTrue(got["last_run_id"])
        self._wait_run(got["last_run_id"])

    def test_09_new_space_target_creates_workspace(self):
        ta = _jwt("owner_ns", "rt-jwt-1")
        self._req("POST", "/v1/workspaces", {"id": "ws-ns-src"}, token=ta)
        self._req("POST", "/v1/workspaces/ws-ns-src/routines", {"id": "rt-ns", "trigger_mode": "once", "delay_seconds": 10, "target_mode": "new_space", "name": "FreshRun", "prompt": "hello fresh"}, token=ta)
        c, trig = self._req("POST", "/v1/routines/rt-ns/trigger", token=ta)
        self.assertEqual(c, 202)
        _, run = self._req("GET", f"/v1/runs/{trig['run_id']}", token=ta)
        self.assertNotEqual(run["workspace_id"], "ws-ns-src")
        self.assertEqual(run["owner_id"], "owner_ns")
        self.assertEqual(run["source"], "routine")
        self._wait_run(trig["run_id"], token=ta)

    def test_10_after_routine_chains_with_prev_output(self):
        self._req("POST", "/v1/workspaces", {"id": "ws-chain"})
        self._req("POST", "/v1/workspaces/ws-chain/routines", {"id": "rt-parent", "trigger_mode": "once", "delay_seconds": 60, "prompt": "step1"})
        c, child = self._req("POST", "/v1/workspaces/ws-chain/routines", {"id": "rt-child", "trigger_mode": "after_routine", "after_routine_id": "rt-parent", "prompt": "step2 {{prev_output}}"})
        self.assertEqual(c, 201)
        _, trig = self._req("POST", "/v1/routines/rt-parent/trigger")
        self._wait_run(trig["run_id"])
        deadline = time.time() + 5.0
        child_got = self.routines.get("default", "rt-child")
        while not child_got.get("last_run_id") and time.time() < deadline:
            time.sleep(0.05)
            child_got = self.routines.get("default", "rt-child")
        self.assertTrue(child_got["last_run_id"])
        c_run = self._wait_run(child_got["last_run_id"])
        self.assertIn("ok:auto:", c_run["prompt"])

    def test_11_on_change_silent_suppresses_run(self):
        self._req("POST", "/v1/workspaces", {"id": "ws-sil"})
        self._req("POST", "/v1/workspaces/ws-sil/routines", {"id": "rt-sil", "trigger_mode": "interval", "interval_sec": 60, "notify_mode": "silent", "prompt": "quiet"})
        _, trig = self._req("POST", "/v1/routines/rt-sil/trigger")
        run = self._wait_run(trig["run_id"])
        self.assertTrue(run["suppressed"])

        old_main = self.runner.main_script
        sil_main = self.base / "sil_main.py"
        sil_main.write_text("import json, sys\nprint(json.dumps({'status': 'done', 'result': '[SILENT]', 'session_id': 's1'}))\n", encoding="utf-8")
        try:
            self.runner.main_script = sil_main
            self._req("POST", "/v1/workspaces/ws-sil/routines", {"id": "rt-oc", "trigger_mode": "interval", "interval_sec": 60, "notify_mode": "on_change", "prompt": "check"})
            _, trig2 = self._req("POST", "/v1/routines/rt-oc/trigger")
            run2 = self._wait_run(trig2["run_id"])
            self.assertTrue(run2["suppressed"])
        finally:
            self.runner.main_script = old_main

    def test_12_patch_updates_and_enforces_tenant_isolation(self):
        ta = _jwt("owner_p1", "rt-jwt-1")
        tb = _jwt("owner_p2", "rt-jwt-1")
        self._req("POST", "/v1/workspaces", {"id": "ws-p1"}, token=ta)
        self._req("POST", "/v1/workspaces/ws-p1/routines", {"id": "rt-p1", "trigger_mode": "once", "delay_seconds": 30, "prompt": "hi"}, token=ta)
        c_ok, upd = self._req("PATCH", "/v1/routines/rt-p1", {"target_mode": "new_space", "notify_mode": "on_change"}, token=ta)
        self.assertEqual(c_ok, 200)
        self.assertEqual(upd["target_mode"], "new_space")
        self.assertEqual(upd["notify_mode"], "on_change")
        c_bad, _ = self._req("PATCH", "/v1/routines/rt-p1", {"target_mode": "same_space"}, token=tb)
        self.assertEqual(c_bad, 404)

    def test_13_git_worktree_isolation_leaves_main_untouched(self):
        import subprocess
        _, ws = self._req("POST", "/v1/workspaces", {"id": "ws-wt", "init_git": True})
        root = Path(ws["root"])
        (root / "app.py").write_text("print('v1')\n", encoding="utf-8")
        subprocess.run(["git", "add", "-A"], cwd=root, check=True, capture_output=True)
        subprocess.run(["git", "-c", "user.name=Dev", "-c", "user.email=dev@local", "commit", "-m", "init"], cwd=root, check=True, capture_output=True)
        # Simulate developer actively editing a dirty file on main
        (root / "dev_wip.txt").write_text("wip\n", encoding="utf-8")

        old_main = self.runner.main_script
        wt_main = self.base / "wt_main.py"
        wt_main.write_text(
            "import json, os\nfrom pathlib import Path\n"
            "Path(os.environ['AGENT_ROOT'], 'auto_fix.py').write_text('fixed=1\\n')\n"
            "print(json.dumps({'status': 'done', 'result': 'fixed', 'session_id': 'w1'}))\n",
            encoding="utf-8",
        )
        try:
            self.runner.main_script = wt_main
            self._req("POST", "/v1/workspaces/ws-wt/routines", {
                "id": "rt-wt", "name": "nightly_tests", "trigger_mode": "once",
                "delay_seconds": 60, "git_isolation": "worktree", "prompt": "fix tests",
            })
            _, trig = self._req("POST", "/v1/routines/rt-wt/trigger")
            run = self._wait_run(trig["run_id"])
            self.assertTrue(run["git_branch"].startswith("swades/auto-"))
            self.assertFalse((root / "auto_fix.py").exists())
            self.assertEqual((root / "dev_wip.txt").read_text(encoding="utf-8"), "wip\n")
            br = subprocess.run(["git", "rev-parse", "--abbrev-ref", "HEAD"], cwd=root, check=True, capture_output=True, text=True).stdout.strip()
            self.assertEqual(br, "main")
            show = subprocess.run(["git", "show", f"{run['git_branch']}:auto_fix.py"], cwd=root, check=True, capture_output=True, text=True).stdout
            self.assertIn("fixed=1", show)
        finally:
            self.runner.main_script = old_main

    def test_14_agent_spawn_depth_and_limit_guardrails(self):
        self._req("POST", "/v1/workspaces", {"id": "ws-guard"})
        c_dep, e_dep = self._req("POST", "/v1/workspaces/ws-guard/routines", {
            "id": "rt-deep", "trigger_mode": "once", "delay_seconds": 10,
            "prompt": "hi", "origin": "agent", "spawn_depth": 3,
        })
        self.assertEqual(c_dep, 400)
        self.assertEqual(e_dep["error"]["code"], "spawn_depth_exceeded")
        for i in range(10):
            c_ok, _ = self._req("POST", "/v1/workspaces/ws-guard/routines", {
                "id": f"rt-g{i}", "trigger_mode": "once", "delay_seconds": 60,
                "prompt": "hi", "origin": "agent", "spawn_depth": 0,
            })
            self.assertEqual(c_ok, 201)
        c_lim, e_lim = self._req("POST", "/v1/workspaces/ws-guard/routines", {
            "id": "rt-g10", "trigger_mode": "once", "delay_seconds": 60,
            "prompt": "hi", "origin": "agent", "spawn_depth": 0,
        })
        self.assertEqual(c_lim, 400)
        self.assertEqual(e_lim["error"]["code"], "routine_limit_reached")

    def test_15_plugin_daemon_fallback_without_engine_home(self):
        from plugins import routines as rt_plugin

        _, ws = self._req("POST", "/v1/workspaces", {"id": "ws-plug"})
        tools = {}

        class _MockApi:
            ToolError = RuntimeError
            need = staticmethod(lambda *a: "need")
            opt = staticmethod(lambda *a: "opt")
            prompt = staticmethod(lambda *a: None)

            def tool(self, name, desc, schema, fn):
                tools[name] = fn

        rt_plugin.setup(_MockApi())
        saved = {k: os.environ.get(k) for k in ("SWADES_ENGINE_HOME", "SWADES_WORKSPACE_ID", "SWADES_DAEMON_URL", "AGENT_ROOT")}
        try:
            os.environ.pop("SWADES_ENGINE_HOME", None)
            os.environ.pop("SWADES_WORKSPACE_ID", None)
            os.environ["SWADES_DAEMON_URL"] = f"http://127.0.0.1:{self.port}"
            os.environ["AGENT_ROOT"] = ws["root"]
            res = json.loads(tools["schedule_routine"]({
                "name": "tui_watch", "trigger_mode": "once", "delay_seconds": 15,
                "git_isolation": "worktree", "prompt": "pytest",
            }))
            self.assertTrue(res["ok"])
            listed = json.loads(tools["list_routines"]({}))
            self.assertTrue(any(r["id"] == res["id"] for r in listed["routines"]))
        finally:
            for k, v in saved.items():
                if v is None:
                    os.environ.pop(k, None)
                else:
                    os.environ[k] = v


if __name__ == "__main__":
    unittest.main()
