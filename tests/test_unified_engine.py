import base64
import hashlib
import hmac
import json
import os
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from engine.api import EngineAPI
from engine.runner import RunManager
from engine.workspaces import WorkspaceStore
from plugins.codeact import setup as codeact_setup
from plugins.connectors.hitl import ApprovalQueue


def _jwt(sub, secret, exp_offset=3600):
    def b64(obj):
        return base64.urlsafe_b64encode(json.dumps(obj).encode()).rstrip(b"=").decode()

    hdr = b64({"alg": "HS256", "typ": "JWT"})
    pay = b64({"sub": sub, "exp": int(time.time() + exp_offset)})
    sig = base64.urlsafe_b64encode(hmac.new(secret.encode(), f"{hdr}.{pay}".encode("ascii"), hashlib.sha256).digest()).rstrip(b"=").decode()
    return f"{hdr}.{pay}.{sig}"


MOCK_MAIN = r"""
import json, os, signal, sys, time
from pathlib import Path

args = sys.argv[1:]
home = Path(os.environ["AGENT_HOME"])
root = Path(os.environ["AGENT_ROOT"])
home.mkdir(parents=True, exist_ok=True)

if "--status" in args:
    print(json.dumps({"spend": 0.0, "halted": (home / "halted").exists()}))
    sys.exit(0)
if "--checkpoints" in args:
    print(json.dumps({"checkpoints": ["cp-001"]}))
    sys.exit(0)
if "--undo" in args:
    (root / "code.txt").write_text("before\n", encoding="utf-8")
    print(f"restored {args[-1] if args else 'latest'}")
    sys.exit(0)
if "--stop" in args:
    (home / "halted").write_text("1")
    print("halted")
    sys.exit(0)
if "--resume" in args:
    (home / "halted").unlink(missing_ok=True)
    print("resumed")
    sys.exit(0)

prompt = args[-1] if args else ""
mode = "plan" if "--plan" in args else "auto"
sess = "abcd1234"
if "--continue" in args:
    idx = args.index("--continue")
    if idx + 1 < len(args):
        sess = args[idx + 1]

if "SLEEP" in prompt:
    p = subprocess_child = None
    print("sleeping", file=sys.stderr, flush=True)
    time.sleep(10)
    sys.exit(0)

print(f"running {mode} profile={os.environ.get('AGENT_PLUGINS')}", file=sys.stderr, flush=True)
if "EDIT_CODE" in prompt and mode == "auto":
    (root / "code.txt").write_text("after\n", encoding="utf-8")
if "MULTI_EVENT" in prompt:
    for i in range(4):
        print(f"step {i}", file=sys.stderr, flush=True)
        time.sleep(0.05)

with open(home / "audit.jsonl", "a", encoding="utf-8") as f:
    f.write(json.dumps({"session": sess, "mode": mode}) + "\n")

print(json.dumps({
    "status": "plan" if mode == "plan" else "done",
    "exit": 0,
    "result": f"ok:{mode}:{sess}",
    "session": sess,
    "checkpoint": "cp-001",
    "ledger": {"tokens_in": 10, "tokens_out": 5},
}))
"""


class TestUnifiedEngine(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        cls.base = Path(cls.tmp.name)
        cls.mock_main = cls.base / "mock_main.py"
        cls.mock_main.write_text(MOCK_MAIN, encoding="utf-8")
        cls.old_env = os.environ.copy()
        os.environ["SWADES_API_TOKEN"] = "tok-secret-1"
        os.environ["SWADES_JWT_SECRET"] = "jwt-secret-1"
        os.environ["SWADES_MAX_CONCURRENT_RUNS"] = "2"
        os.environ["SWADES_ENGINE_HOME"] = str(cls.base / "engine_home")
        os.environ["SWADES_WORKSPACES_DIR"] = str(cls.base / "workspaces")
        os.environ["SWADES_STATE_DIR"] = str(cls.base / "state")

        cls.store = WorkspaceStore(ROOT)
        cls.hitl = ApprovalQueue()
        cls.runner = RunManager(cls.store, hitl=cls.hitl, main_script=cls.mock_main, plugin_dir=ROOT / "plugins")
        cls.hitl.on_event = cls.runner.emit_hitl_event
        cls.api = EngineAPI(cls.store, cls.runner)

        from http.server import BaseHTTPRequestHandler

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

            def do_DELETE(self):
                api_ref.handle(self, "DELETE", self.path)

        cls.srv = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        cls.port = cls.srv.server_address[1]
        cls.t = threading.Thread(target=cls.srv.serve_forever, daemon=True)
        cls.t.start()

    @classmethod
    def tearDownClass(cls):
        cls.srv.shutdown()
        cls.srv.server_close()
        os.environ.clear()
        os.environ.update(cls.old_env)
        cls.tmp.cleanup()

    def _req(self, method, path, body=None, token="tok-secret-1"):
        headers = {}
        if token is not None:
            headers["Authorization"] = f"Bearer {token}"
        data = None
        if body is not None:
            data = json.dumps(body).encode("utf-8")
            headers["Content-Type"] = "application/json"
        req = urllib.request.Request(f"http://127.0.0.1:{self.port}{path}", data=data, headers=headers, method=method)
        try:
            with urllib.request.urlopen(req, timeout=10) as r:
                return r.status, json.loads(r.read().decode("utf-8"))
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read().decode("utf-8"))

    def _wait_run(self, rid, token="tok-secret-1", target_statuses=("done", "error", "cancelled", "awaiting_approval", "rejected")):
        for _ in range(80):
            code, r = self._req("GET", f"/v1/runs/{rid}", token=token)
            if code == 200 and r.get("status") in target_statuses:
                return r
            time.sleep(0.05)
        self.fail(f"run {rid} did not reach {target_statuses}")

    def test_01_main_selftest(self):
        r = subprocess.run([sys.executable, str(ROOT / "main.py"), "--selftest"], capture_output=True, text=True, timeout=60)
        self.assertEqual(r.returncode, 0, r.stderr)

    def test_02_auth_and_jwt_tenant_isolation(self):
        c1, _ = self._req("GET", "/v1/workspaces", token=None)
        self.assertEqual(c1, 401)
        c2, _ = self._req("GET", "/v1/workspaces", token="wrong")
        self.assertEqual(c2, 401)
        tok_a = _jwt("owner_a", "jwt-secret-1")
        tok_b = _jwt("owner_b", "jwt-secret-1")
        ca, ws = self._req("POST", "/v1/workspaces", {"id": "ws-iso", "name": "A"}, token=tok_a)
        self.assertEqual(ca, 201)
        cb, _ = self._req("GET", f"/v1/workspaces/{ws['id']}", token=tok_b)
        self.assertEqual(cb, 404)

    def test_03_path_traversal_and_atomic_restart(self):
        c, _ = self._req("POST", "/v1/workspaces", {"id": "../escape"})
        self.assertEqual(c, 400)
        c2, ws = self._req("POST", "/v1/workspaces", {"id": "ws-persist", "name": "Persist"})
        self.assertEqual(c2, 201)
        reloaded = WorkspaceStore(ROOT)
        got = reloaded.get_workspace("default", ws["id"])
        self.assertEqual(got["name"], "Persist")

    def test_04_workspace_lock_409_and_release(self):
        c, ws = self._req("POST", "/v1/workspaces", {"id": "ws-lock"})
        self.assertEqual(c, 201)
        c1, r1 = self._req("POST", f"/v1/workspaces/{ws['id']}/runs", {"prompt": "SLEEP"})
        self.assertEqual(c1, 202)
        c2, e2 = self._req("POST", f"/v1/workspaces/{ws['id']}/runs", {"prompt": "quick"})
        self.assertEqual(c2, 409)
        self.assertEqual(e2["error"]["code"], "workspace_busy")
        self.assertEqual(e2["error"]["details"]["active_run_id"], r1["id"])
        self._req("POST", f"/v1/runs/{r1['id']}/cancel")
        c3, r3 = self._req("POST", f"/v1/workspaces/{ws['id']}/runs", {"prompt": "quick"})
        self.assertEqual(c3, 202)
        self._wait_run(r3["id"])

    def test_05_non_tech_workspace_routes_to_bot_no_git(self):
        c, ws = self._req("POST", "/v1/workspaces", {"id": "ws-nontech"})
        self.assertEqual(c, 201)
        self.assertFalse(ws["has_git"])
        cr, run = self._req("POST", f"/v1/workspaces/{ws['id']}/runs", {"prompt": "fix the tone in my email"})
        self.assertEqual(cr, 202)
        fin = self._wait_run(run["id"])
        self.assertEqual(fin["resolved_profile"], "bot")
        cd, diff = self._req("GET", f"/v1/workspaces/{ws['id']}/diff")
        self.assertEqual(cd, 200)
        self.assertFalse(diff["has_git"])
        self.assertIsNone(diff["diff"])

    def test_06_git_workspace_routes_code_and_isolates_branch(self):
        c, ws = self._req("POST", "/v1/workspaces", {"id": "ws-git", "init_git": True})
        self.assertEqual(c, 201)
        subprocess.run(["git", "config", "user.email", "a@b.c"], cwd=ws["root"], check=True)
        subprocess.run(["git", "config", "user.name", "Tester"], cwd=ws["root"], check=True)
        (Path(ws["root"]) / "code.txt").write_text("before\n", encoding="utf-8")
        subprocess.run(["git", "add", "."], cwd=ws["root"], check=True)
        subprocess.run(["git", "commit", "-m", "init"], cwd=ws["root"], check=True, capture_output=True)

        cr, run = self._req("POST", f"/v1/workspaces/{ws['id']}/runs", {"prompt": "EDIT_CODE"})
        self.assertEqual(cr, 202)
        fin = self._wait_run(run["id"])
        self.assertEqual(fin["resolved_profile"], "code")
        self.assertEqual(fin["branch"], f"swades/{run['id']}")
        cd, diff = self._req("GET", f"/v1/workspaces/{ws['id']}/diff")
        self.assertTrue(diff["has_git"])
        self.assertIn("after", diff["diff"])
        br_main = subprocess.run(["git", "show", "main:code.txt"], cwd=ws["root"], capture_output=True, text=True)
        self.assertEqual(br_main.stdout.strip(), "before")

    def test_07_bot_then_code_shares_session_id(self):
        c, ws = self._req("POST", "/v1/workspaces", {"id": "ws-shared"})
        self.assertEqual(c, 201)
        _, r1 = self._req("POST", f"/v1/workspaces/{ws['id']}/runs", {"prompt": "summarize my inbox", "profile": "bot"})
        f1 = self._wait_run(r1["id"])
        _, r2 = self._req("POST", f"/v1/workspaces/{ws['id']}/runs", {"prompt": "write script", "profile": "code", "continue_session": f1["session_id"]})
        f2 = self._wait_run(r2["id"])
        self.assertEqual(f2["status"], "done")
        self.assertIn("write script", f2["prompt"])

    def test_08_two_phase_plan_approve_and_undo(self):
        c, ws = self._req("POST", "/v1/workspaces", {"id": "ws-plan"})
        self.assertEqual(c, 201)
        (Path(ws["root"]) / "code.txt").write_text("before\n", encoding="utf-8")
        _, r = self._req("POST", f"/v1/workspaces/{ws['id']}/runs", {"prompt": "EDIT_CODE", "mode": "plan"})
        f_plan = self._wait_run(r["id"])
        self.assertEqual(f_plan["status"], "awaiting_approval")
        self.assertEqual((Path(ws["root"]) / "code.txt").read_text(encoding="utf-8"), "before\n")

        ca, r_app = self._req("POST", f"/v1/runs/{r['id']}/approve")
        self.assertEqual(ca, 202)
        f_done = self._wait_run(r_app["id"])
        self.assertEqual(f_done["status"], "done")
        self.assertEqual(f_done["ledger"]["tokens_in"], 10)
        self.assertEqual((Path(ws["root"]) / "code.txt").read_text(encoding="utf-8"), "after\n")

        cu, undo_res = self._req("POST", f"/v1/workspaces/{ws['id']}/undo", {"checkpoint_id": f_done["checkpoint_id"]})
        self.assertEqual(cu, 200)
        self.assertEqual((Path(ws["root"]) / "code.txt").read_text(encoding="utf-8"), "before\n")

    def test_09_sse_replay_last_event_id(self):
        c, ws = self._req("POST", "/v1/workspaces", {"id": "ws-sse"})
        self.assertEqual(c, 201)
        _, r = self._req("POST", f"/v1/workspaces/{ws['id']}/runs", {"prompt": "MULTI_EVENT"})
        self._wait_run(r["id"])

        req1 = urllib.request.Request(f"http://127.0.0.1:{self.port}/v1/runs/{r['id']}/events", headers={"Authorization": "Bearer tok-secret-1"})
        with urllib.request.urlopen(req1, timeout=5) as resp:
            raw1 = resp.read().decode("utf-8")
        ids1 = [int(ln.split(": ", 1)[1]) for ln in raw1.splitlines() if ln.startswith("id: ")]
        self.assertGreaterEqual(len(ids1), 3)

        req2 = urllib.request.Request(f"http://127.0.0.1:{self.port}/v1/runs/{r['id']}/events", headers={"Authorization": "Bearer tok-secret-1", "Last-Event-ID": str(ids1[1])})
        with urllib.request.urlopen(req2, timeout=5) as resp:
            raw2 = resp.read().decode("utf-8")
        ids2 = [int(ln.split(": ", 1)[1]) for ln in raw2.splitlines() if ln.startswith("id: ")]
        self.assertEqual(ids2, ids1[2:])

    def test_10_cancel_kills_process_group(self):
        c, ws = self._req("POST", "/v1/workspaces", {"id": "ws-cancel"})
        self.assertEqual(c, 201)
        _, r = self._req("POST", f"/v1/workspaces/{ws['id']}/runs", {"prompt": "SLEEP"})
        time.sleep(0.2)
        with self.runner._lock:
            proc = self.runner._procs.get(r["id"])
        cc, res = self._req("POST", f"/v1/runs/{r['id']}/cancel")
        self.assertEqual(cc, 200)
        self.assertEqual(res["status"], "cancelled")
        self.assertEqual(res["exit_code"], 130)
        if proc is not None:
            self.assertIsNotNone(proc.poll())

    def test_11_crash_recovery_marks_interrupted(self):
        _, ws = self._req("POST", "/v1/workspaces", {"id": "ws-crash"})
        stale_id = "stale1234"
        stale_run = {"id": stale_id, "owner_id": "default", "workspace_id": ws["id"], "status": "running", "session_id": "sess9999"}
        (self.runner.runs_dir / f"{stale_id}.json").write_text(json.dumps(stale_run), encoding="utf-8")
        self.store.update_workspace("default", ws["id"], active_run_id=stale_id, last_session_id="sess9999")

        rec = self.runner.recover_on_startup()
        self.assertIn(stale_id, rec["interrupted_runs"])
        loaded = self.runner.get_run("default", stale_id)
        self.assertEqual(loaded["status"], "interrupted")
        self.assertEqual(loaded["session_id"], "sess9999")
        self.assertEqual(self.store.get_workspace("default", ws["id"])["active_run_id"], "")

    def test_12_concurrency_limit_429(self):
        _, w1 = self._req("POST", "/v1/workspaces", {"id": "ws-c1"})
        _, w2 = self._req("POST", "/v1/workspaces", {"id": "ws-c2"})
        _, w3 = self._req("POST", "/v1/workspaces", {"id": "ws-c3"})
        _, r1 = self._req("POST", f"/v1/workspaces/{w1['id']}/runs", {"prompt": "SLEEP"})
        _, r2 = self._req("POST", f"/v1/workspaces/{w2['id']}/runs", {"prompt": "SLEEP"})
        c3, e3 = self._req("POST", f"/v1/workspaces/{w3['id']}/runs", {"prompt": "SLEEP"})
        self.assertEqual(c3, 429)
        self.assertEqual(e3["error"]["code"], "concurrency_limit")
        self._req("POST", f"/v1/runs/{r1['id']}/cancel")
        self._req("POST", f"/v1/runs/{r2['id']}/cancel")

    def test_13_codeact_isolation_and_env_scrub(self):
        with tempfile.TemporaryDirectory() as ws_tmp:
            outside = self.base / "secret_outside.txt"
            outside.write_text("TOP_SECRET", encoding="utf-8")
            os.environ["AGENT_API_KEY"] = "provider-secret-xyz"
            tools = {}
            exits = []
            cfg = SimpleNamespace(
                root=Path(ws_tmp),
                run_env=frozenset({"PATH", "HOME", "LANG"}),
                sandbox="off",
                sandbox_net=False,
            )

            class Api:
                pass

            api = Api()
            api.cfg = cfg
            api.ToolError = RuntimeError
            api.need = lambda k="string": (k, True)
            api.num = lambda k, d: d
            api.clip = lambda s, n: s[:n]
            api.tool = lambda name, desc, schema, fn: tools.__setitem__(name, fn)
            api.prompt = lambda p: None
            api.on_exit = lambda fn: exits.append(fn)

            codeact_setup(api)
            try:
                out_env = tools["python"]({"code": "import os; print({k: v for k, v in os.environ.items() if 'SECRET' in k or 'TOKEN' in k or 'API_KEY' in k})"})
                self.assertEqual(out_env.strip(), "{}")
                out_fs = tools["python"]({"code": f"print(open({str(outside)!r}).read())"})
                self.assertIn("PermissionError", out_fs)
                self.assertNotIn("TOP_SECRET", out_fs)
            finally:
                for fn in exits:
                    fn()


if __name__ == "__main__":
    unittest.main()
