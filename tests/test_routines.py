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


if __name__ == "__main__":
    unittest.main()
