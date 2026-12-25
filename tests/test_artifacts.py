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
from engine.runner import RunManager
from engine.workspaces import WorkspaceStore
from tests.test_unified_engine import _jwt

MOCK_ART_MAIN = r"""
import json, os, sys
from pathlib import Path

args = sys.argv[1:]
root = Path(os.environ["AGENT_ROOT"])
(root / "app").mkdir(parents=True, exist_ok=True)
(root / "app" / "main.py").write_text("print('hello')\n", encoding="utf-8")
(root / "index.html").write_text("<h1>Swades</h1>", encoding="utf-8")
print(json.dumps({"status": "done", "exit": 0, "result": "Created files", "session": "abcd1234", "checkpoint": "cp-1", "ledger": {"tokens_in": 5, "tokens_out": 5}}))
"""


class TestArtifacts(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        cls.base = Path(cls.tmp.name)
        cls.mock_main = cls.base / "mock_main.py"
        cls.mock_main.write_text(MOCK_ART_MAIN, encoding="utf-8")
        cls.old_env = os.environ.copy()
        os.environ["SWADES_API_TOKEN"] = "art-tok-1"
        os.environ["SWADES_JWT_SECRET"] = "art-jwt-1"
        os.environ["SWADES_ENGINE_HOME"] = str(cls.base / "engine_home")
        os.environ["SWADES_WORKSPACES_DIR"] = str(cls.base / "workspaces")
        os.environ["SWADES_STATE_DIR"] = str(cls.base / "state")

        cls.store = WorkspaceStore(ROOT)
        cls.runner = RunManager(cls.store, main_script=cls.mock_main, plugin_dir=ROOT / "plugins")
        cls.api = EngineAPI(cls.store, cls.runner)
        api_ref = cls.api

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_GET(self):
                api_ref.handle(self, "GET", self.path)

            def do_POST(self):
                api_ref.handle(self, "POST", self.path)

        cls.srv = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        cls.port = cls.srv.server_address[1]
        threading.Thread(target=cls.srv.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        cls.srv.shutdown()
        cls.srv.server_close()
        os.environ.clear()
        os.environ.update(cls.old_env)
        cls.tmp.cleanup()

    def _req(self, method, path, body=None, token="art-tok-1"):
        headers = {"Authorization": f"Bearer {token}"}
        data = None
        if body is not None:
            data = json.dumps(body).encode("utf-8")
            headers["Content-Type"] = "application/json"
        req = urllib.request.Request(f"http://127.0.0.1:{self.port}{path}", data=data, headers=headers, method=method)
        try:
            with urllib.request.urlopen(req, timeout=10) as r:
                return r.status, dict(r.headers), r.read()
        except urllib.error.HTTPError as e:
            return e.code, dict(e.headers), e.read()

    def test_01_run_diff_and_sse_done_artifacts(self):
        c, _, raw = self._req("POST", "/v1/workspaces", {"id": "ws-art"})
        self.assertEqual(c, 201)
        cr, _, rraw = self._req("POST", "/v1/workspaces/ws-art/runs", {"prompt": "build app"})
        self.assertEqual(cr, 202)
        rid = json.loads(rraw)["id"]

        for _ in range(50):
            _, _, graw = self._req("GET", f"/v1/runs/{rid}")
            if json.loads(graw)["status"] == "done":
                break
            time.sleep(0.05)

        _, _, ev_raw = self._req("GET", f"/v1/runs/{rid}/events")
        ev_txt = ev_raw.decode("utf-8")
        self.assertIn("event: done", ev_txt)
        done_line = [ln for ln in ev_txt.splitlines() if ln.startswith("data: ")][-1]
        done_data = json.loads(done_line[6:])
        paths = [a["path"] for a in done_data["artifacts"]]
        self.assertIn("app/main.py", paths)
        self.assertIn("index.html", paths)

    def test_02_list_raw_traversal_and_cross_tenant(self):
        ta = _jwt("owner_a", "art-jwt-1")
        tb = _jwt("owner_b", "art-jwt-1")
        c, _, wraw = self._req("POST", "/v1/workspaces", {"id": "ws-ta"}, token=ta)
        self.assertEqual(c, 201)
        ws = json.loads(wraw)
        (Path(ws["root"]) / "hello.txt").write_text("hi world", encoding="utf-8")

        cl, _, lraw = self._req("GET", "/v1/workspaces/ws-ta/artifacts", token=ta)
        self.assertEqual(cl, 200)
        self.assertEqual([x["path"] for x in json.loads(lraw)["artifacts"]], ["hello.txt"])

        cr, hdrs, braw = self._req("GET", "/v1/workspaces/ws-ta/artifacts/raw?path=hello.txt&download=1", token=ta)
        self.assertEqual(cr, 200)
        self.assertEqual(braw, b"hi world")
        self.assertEqual(hdrs.get("X-Content-Type-Options"), "nosniff")
        self.assertIn("attachment", hdrs.get("Content-Disposition", ""))

        ct, _, _ = self._req("GET", "/v1/workspaces/ws-ta/artifacts/raw?path=../../etc/passwd", token=ta)
        self.assertIn(ct, (400, 403))

        cx, _, _ = self._req("GET", "/v1/workspaces/ws-ta/artifacts/raw?path=hello.txt", token=tb)
        self.assertEqual(cx, 404)

    def test_03_archive_zip_export(self):
        import io
        import zipfile
        c, _, wraw = self._req("POST", "/v1/workspaces", {"id": "ws-zip"})
        self.assertEqual(c, 201)
        ws = json.loads(wraw)
        root = Path(ws["root"])
        (root / "src").mkdir()
        (root / "src" / "app.py").write_text("x = 1\n", encoding="utf-8")
        (root / "__pycache__").mkdir()
        (root / "__pycache__" / "x.pyc").write_bytes(b"00")
        cz, hdrs, zraw = self._req("GET", "/v1/workspaces/ws-zip/artifacts/archive")
        self.assertEqual(cz, 200)
        self.assertEqual(hdrs.get("Content-Type"), "application/zip")
        self.assertIn("ws-zip.zip", hdrs.get("Content-Disposition", ""))
        with zipfile.ZipFile(io.BytesIO(zraw)) as zf:
            self.assertEqual(zf.namelist(), ["src/app.py"])


if __name__ == "__main__":
    unittest.main()
