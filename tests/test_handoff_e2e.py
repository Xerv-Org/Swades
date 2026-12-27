"""Comprehensive offline E2E verification for Swades Ephemeral Workspace Handoff."""

import hashlib
import http.server
import io
import json
import os
import shutil
import socketserver
import subprocess
import sys
import tarfile
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import handoff_cli
from engine.api import EngineAPI
from engine.handoff_pack import SecurityError, apply_pull_to_pc, pack_workspace, unpack_to_sandbox
from engine.handoff_sandbox import resolve_jailed_path, run_sandboxed_command
from engine.runner import RunManager
from engine.workspaces import WorkspaceStore


class _TestServer(socketserver.ThreadingMixIn, http.server.HTTPServer):
    daemon_threads = True


def _start_api_server(engine_home):
    ws_store = WorkspaceStore(ROOT, engine_home=engine_home)
    runner = RunManager(ws_store, ROOT / "main.py")
    api = EngineAPI(ws_store, runner)

    class Handler(http.server.BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_OPTIONS(self):
            api.handle(self, "OPTIONS", self.path)

        def do_GET(self):
            if not api.handle(self, "GET", self.path):
                self.send_response(404)
                self.end_headers()

        def do_POST(self):
            if not api.handle(self, "POST", self.path):
                self.send_response(404)
                self.end_headers()

        def do_DELETE(self):
            if not api.handle(self, "DELETE", self.path):
                self.send_response(404)
                self.end_headers()

    srv = _TestServer(("127.0.0.1", 0), Handler)
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    return srv, api, f"http://127.0.0.1:{srv.server_port}"


def _req(url, method="GET", token="", body=None, raw_bytes=None, headers=None):
    hdrs = dict(headers or {})
    if token:
        hdrs["Authorization"] = f"Bearer {token}"
    data = raw_bytes
    if body is not None:
        hdrs.setdefault("Content-Type", "application/json")
        data = json.dumps(body).encode("utf-8")
    r = urllib.request.Request(url, data=data, headers=hdrs, method=method)
    try:
        with urllib.request.urlopen(r, timeout=15) as resp:
            return resp.status, dict(resp.headers), resp.read()
    except urllib.error.HTTPError as exc:
        return exc.code, dict(exc.headers), exc.read()


class TestHandoffE2E(unittest.TestCase):
    def setUp(self):
        self._old_tok = os.environ.get("SWADES_API_TOKEN")
        self._old_cloud = os.environ.get("SWADES_CLOUD_MODE")
        os.environ["SWADES_API_TOKEN"] = "admin_test_tok"
        os.environ["SWADES_CLOUD_MODE"] = "1"
        self.td = tempfile.TemporaryDirectory()
        self.base = Path(self.td.name)
        self.srv, self.api, self.url = _start_api_server(self.base / "engine")

    def tearDown(self):
        self.srv.shutdown()
        self.srv.server_close()
        self.td.cleanup()
        if self._old_tok is None:
            os.environ.pop("SWADES_API_TOKEN", None)
        else:
            os.environ["SWADES_API_TOKEN"] = self._old_tok
        if self._old_cloud is None:
            os.environ.pop("SWADES_CLOUD_MODE", None)
        else:
            os.environ["SWADES_CLOUD_MODE"] = self._old_cloud

    def _pair_user(self, uid="u_test"):
        _, _, raw = _req(f"{self.url}/v1/auth/device/start", "POST", body={"device_name": "TestPC"})
        start = json.loads(raw)
        self.api.handoffs.auth.approve_device_code(start["user_code"], uid, username=uid)
        _, _, pr = _req(f"{self.url}/v1/auth/device/poll", "POST", body={"device_code": start["device_code"]})
        return json.loads(pr)["token"]

    def _push_dir(self, local_dir, token, ws_name="Repo"):
        bpath = self.base / f"push_{time.time_ns()}.tar.gz"
        manifest, sha = pack_workspace(local_dir, bpath, workspace_name=ws_name)
        raw = bpath.read_bytes()
        st, _, body = _req(
            f"{self.url}/v1/handoffs/push",
            "POST",
            token=token,
            raw_bytes=raw,
            headers={
                "Content-Type": "application/gzip",
                "X-Swades-Manifest-SHA256": sha,
                "X-Swades-Device": "TestPC",
                "X-Swades-Workspace-Name": ws_name,
            },
        )
        return st, json.loads(body), manifest

    def test_01_git_repo_full_roundtrip(self):
        tok = self._pair_user("git_user")
        pc = self.base / "pc_git"
        pc.mkdir()
        subprocess.run(["git", "init"], cwd=pc, check=True, capture_output=True)
        subprocess.run(["git", "config", "user.email", "t@t.com"], cwd=pc, check=True)
        subprocess.run(["git", "config", "user.name", "Tester"], cwd=pc, check=True)
        (pc / ".gitignore").write_text("node_modules/\n", encoding="utf-8")
        (pc / "node_modules").mkdir()
        (pc / "node_modules" / "skip.js").write_text("ignored", encoding="utf-8")
        (pc / "tracked.py").write_text("v = 1\n", encoding="utf-8")
        (pc / "to_delete.txt").write_text("bye\n", encoding="utf-8")
        subprocess.run(["git", "add", ".gitignore", "tracked.py", "to_delete.txt"], cwd=pc, check=True)
        subprocess.run(["git", "commit", "-m", "init"], cwd=pc, check=True, capture_output=True)

        # Staged + unstaged + untracked + binary
        (pc / "staged.txt").write_text("staged\n", encoding="utf-8")
        subprocess.run(["git", "add", "staged.txt"], cwd=pc, check=True)
        (pc / "tracked.py").write_text("v = 2\n", encoding="utf-8")
        (pc / "untracked.txt").write_text("hello\n", encoding="utf-8")
        (pc / "blob.bin").write_bytes(b"\x00\x01\x02\xff")

        st, res, _ = self._push_dir(pc, tok, "GitProj")
        self.assertEqual(st, 201)
        hid = res["handoff_id"]
        repo = self.api.handoffs.sandbox.repo_dir(hid)
        self.assertFalse((repo / "node_modules" / "skip.js").exists())
        self.assertEqual((repo / "tracked.py").read_text(), "v = 2\n")
        self.assertEqual((repo / "blob.bin").read_bytes(), b"\x00\x01\x02\xff")

        # Server edits: modify, add, delete
        (repo / "tracked.py").write_text("v = 3\n", encoding="utf-8")
        (repo / "remote_new.py").write_text("new = True\n", encoding="utf-8")
        (repo / "to_delete.txt").unlink()

        pst, hdrs, pbytes = _req(f"{self.url}/v1/handoffs/{hid}/pull", "GET", token=tok)
        self.assertEqual(pst, 200)
        pfile = self.base / "pull1.tar.gz"
        pfile.write_bytes(pbytes)
        applied = apply_pull_to_pc(pc, pfile, strategy="safe", handoff_id=hid)
        self.assertEqual((pc / "tracked.py").read_text(), "v = 3\n")
        self.assertEqual((pc / "remote_new.py").read_text(), "new = True\n")
        self.assertFalse((pc / "to_delete.txt").exists())
        self.assertEqual(applied["conflicts"], [])

    def test_02_plain_folder_roundtrip(self):
        tok = self._pair_user("plain_user")
        pc = self.base / "pc_plain"
        pc.mkdir()
        (pc / "notes.txt").write_text("alpha\n", encoding="utf-8")
        st, res, _ = self._push_dir(pc, tok, "PlainFolder")
        self.assertEqual(st, 201)
        hid = res["handoff_id"]
        repo = self.api.handoffs.sandbox.repo_dir(hid)
        (repo / "notes.txt").write_text("beta\n", encoding="utf-8")
        _, _, pbytes = _req(f"{self.url}/v1/handoffs/{hid}/pull", "GET", token=tok)
        pf = self.base / "pull2.tar.gz"
        pf.write_bytes(pbytes)
        apply_pull_to_pc(pc, pf, handoff_id=hid)
        self.assertEqual((pc / "notes.txt").read_text(), "beta\n")

    def test_03_workspace_state_continuity(self):
        pc = self.base / "pc_state"
        pc.mkdir()
        (pc / "a.py").write_text("x=1\n", encoding="utf-8")
        st_dir = self.base / "local_state"
        (st_dir / "agents").mkdir(parents=True)
        (st_dir / "memory.json").write_text('{"fact":"survives"}', encoding="utf-8")
        (st_dir / "agents" / "ag_1.json").write_text('{"name":"Scout"}', encoding="utf-8")

        bpath = self.base / "state_push.tar.gz"
        pack_workspace(pc, bpath, state_dir=st_dir)
        srv_repo = self.base / "srv_repo"
        srv_state = self.base / "srv_state"
        unpack_to_sandbox(bpath, srv_repo, state_dest=srv_state)
        self.assertEqual((srv_state / "memory.json").read_text(), '{"fact":"survives"}')
        self.assertEqual((srv_state / "agents" / "ag_1.json").read_text(), '{"name":"Scout"}')

    def test_04_two_phase_pull_and_ack_wipe(self):
        tok = self._pair_user("wipe_user")
        pc = self.base / "pc_wipe"
        pc.mkdir()
        (pc / "main.py").write_text("print(1)\n", encoding="utf-8")
        _, res, _ = self._push_dir(pc, tok)
        hid = res["handoff_id"]

        pst, hdrs, _ = _req(f"{self.url}/v1/handoffs/{hid}/pull", "GET", token=tok)
        self.assertEqual(pst, 200)
        bsha = hdrs.get("X-Swades-Bundle-SHA256")
        self.assertTrue(self.api.handoffs.sandbox.handoff_dir(hid).exists())
        self.assertEqual(self.api.handoffs.sandbox.read_meta(hid)["status"], "pulled_pending_wipe")

        # Wrong sha -> 409
        wst, _, _ = _req(f"{self.url}/v1/handoffs/{hid}/ack-wipe", "POST", token=tok, body={"bundle_sha256": "0" * 64})
        self.assertEqual(wst, 409)
        self.assertTrue(self.api.handoffs.sandbox.handoff_dir(hid).exists())

        # Exact sha -> 200 and deleted
        ast, _, _ = _req(f"{self.url}/v1/handoffs/{hid}/ack-wipe", "POST", token=tok, body={"bundle_sha256": bsha})
        self.assertEqual(ast, 200)
        self.assertFalse(self.api.handoffs.sandbox.handoff_dir(hid).exists())

    def test_05_dirty_pc_conflict_protection(self):
        tok = self._pair_user("conf_user")
        pc = self.base / "pc_conf"
        pc.mkdir()
        (pc / "app.py").write_text("base\n", encoding="utf-8")
        _, res, _ = self._push_dir(pc, tok)
        hid = res["handoff_id"]

        (self.api.handoffs.sandbox.repo_dir(hid) / "app.py").write_text("server_edit\n", encoding="utf-8")
        (pc / "app.py").write_text("pc_edit\n", encoding="utf-8")

        _, _, pbytes = _req(f"{self.url}/v1/handoffs/{hid}/pull", "GET", token=tok)
        pf = self.base / "pull_conf.tar.gz"
        pf.write_bytes(pbytes)
        applied = apply_pull_to_pc(pc, pf, strategy="safe", handoff_id=hid)
        self.assertEqual((pc / "app.py").read_text(), "pc_edit\n")
        self.assertEqual((pc / "app.py.swades-remote").read_text(), "server_edit\n")
        self.assertIn("app.py", applied["conflicts"])
        self.assertTrue((pc / ".swades_backup" / hid / "app.py").is_file())

    def test_06_git_branch_pull_strategy(self):
        tok = self._pair_user("br_user")
        pc = self.base / "pc_br"
        pc.mkdir()
        subprocess.run(["git", "init", "-b", "main"], cwd=pc, check=True, capture_output=True)
        subprocess.run(["git", "config", "user.email", "t@t.com"], cwd=pc, check=True)
        subprocess.run(["git", "config", "user.name", "Tester"], cwd=pc, check=True)
        (pc / "f.py").write_text("v1\n", encoding="utf-8")
        subprocess.run(["git", "add", "f.py"], cwd=pc, check=True)
        subprocess.run(["git", "commit", "-m", "init"], cwd=pc, check=True, capture_output=True)

        _, res, _ = self._push_dir(pc, tok)
        hid = res["handoff_id"]
        (self.api.handoffs.sandbox.repo_dir(hid) / "f.py").write_text("v2\n", encoding="utf-8")
        _, _, pbytes = _req(f"{self.url}/v1/handoffs/{hid}/pull", "GET", token=tok)
        pf = self.base / "pull_br.tar.gz"
        pf.write_bytes(pbytes)
        apply_pull_to_pc(pc, pf, strategy="branch", handoff_id=hid)
        br = subprocess.run(["git", "rev-parse", "--abbrev-ref", "HEAD"], cwd=pc, capture_output=True, text=True).stdout.strip()
        self.assertTrue(br.startswith("swades/handoff-"))
        self.assertEqual((pc / "f.py").read_text(), "v2\n")

    def test_07_tar_slip_attack_rejected(self):
        mal = self.base / "evil.tar.gz"
        with tarfile.open(mal, "w:gz") as tf:
            ti = tarfile.TarInfo(name="../../evil.txt")
            data = b"pwn"
            ti.size = len(data)
            tf.addfile(ti, io.BytesIO(data))
        dest = self.base / "jail"
        with self.assertRaises(SecurityError):
            unpack_to_sandbox(mal, dest)
        self.assertFalse((self.base / "evil.txt").exists())

        mal_sym = self.base / "evil_sym.tar.gz"
        with tarfile.open(mal_sym, "w:gz") as tf:
            ti = tarfile.TarInfo(name="files/leak")
            ti.type = tarfile.SYMTYPE
            ti.linkname = "/etc/passwd"
            tf.addfile(ti)
        with self.assertRaises(SecurityError):
            unpack_to_sandbox(mal_sym, dest)

    def test_08_agent_file_tool_jail_escape_rejected(self):
        jail = self.base / "agent_jail"
        jail.mkdir()
        with self.assertRaises(PermissionError):
            resolve_jailed_path(jail, "../secret.txt")

    def test_09_sandbox_env_scrubbing_and_runaway_kill(self):
        jail = self.base / "cmd_jail"
        jail.mkdir()
        os.environ["GROQ_API_KEY"] = "secret_groq_key"
        try:
            rc, out, timed = run_sandboxed_command(
                [sys.executable, "-c", "import os; print('GROQ_IN_ENV=' + str('GROQ_API_KEY' in os.environ))"],
                jail,
                timeout=5,
            )
            self.assertEqual(rc, 0)
            self.assertFalse(timed)
            self.assertIn("GROQ_IN_ENV=False", out)

            rc2, _, timed2 = run_sandboxed_command(
                [sys.executable, "-c", "import time; time.sleep(30)"],
                jail,
                timeout=1,
            )
            self.assertTrue(timed2)
            self.assertEqual(rc2, 124)
        finally:
            os.environ.pop("GROQ_API_KEY", None)

    def test_10_disk_quota_enforcement(self):
        old_q = os.environ.get("SWADES_HANDOFF_DISK_QUOTA_MB")
        os.environ["SWADES_HANDOFF_DISK_QUOTA_MB"] = "0"
        try:
            tok = self._pair_user("q_user")
            pc = self.base / "pc_q"
            pc.mkdir()
            (pc / "big.txt").write_text("x" * 2048, encoding="utf-8")
            st, _, _ = self._push_dir(pc, tok)
            self.assertEqual(st, 507)
        finally:
            if old_q is None:
                os.environ.pop("SWADES_HANDOFF_DISK_QUOTA_MB", None)
            else:
                os.environ["SWADES_HANDOFF_DISK_QUOTA_MB"] = old_q

    def test_11_device_login_flow_e2e_single_use(self):
        st, _, raw = _req(f"{self.url}/v1/auth/device/start", "POST", body={"device_name": "Laptop"})
        self.assertEqual(st, 200)
        d = json.loads(raw)
        _, _, p1 = _req(f"{self.url}/v1/auth/device/poll", "POST", body={"device_code": d["device_code"]})
        self.assertEqual(json.loads(p1)["status"], "pending")

        ast, _, _ = _req(f"{self.url}/v1/auth/device/approve", "POST", token="admin_test_tok", body={"user_code": d["user_code"]})
        self.assertEqual(ast, 200)

        pst, _, p2 = _req(f"{self.url}/v1/auth/device/poll", "POST", body={"device_code": d["device_code"]})
        self.assertEqual(pst, 200)
        tok = json.loads(p2)["token"]
        self.assertTrue(tok.startswith("swd_"))

        # Replay fails (single-use)
        pst2, _, _ = _req(f"{self.url}/v1/auth/device/poll", "POST", body={"device_code": d["device_code"]})
        self.assertEqual(pst2, 404)

    def test_12_multi_tenant_isolation(self):
        tok_a = self._pair_user("user_a")
        tok_b = self._pair_user("user_b")
        pc = self.base / "pc_iso"
        pc.mkdir()
        (pc / "a.txt").write_text("secret", encoding="utf-8")
        _, res, _ = self._push_dir(pc, tok_a)
        hid = res["handoff_id"]

        for method, ep, body in [
            ("GET", f"/v1/handoffs/{hid}/status", None),
            ("GET", f"/v1/handoffs/{hid}/pull", None),
            ("POST", f"/v1/handoffs/{hid}/ack-wipe", {"bundle_sha256": "abc"}),
            ("DELETE", f"/v1/handoffs/{hid}", None),
        ]:
            code, _, _ = _req(f"{self.url}{ep}", method, token=tok_b, body=body)
            self.assertEqual(code, 404)

    def test_13_ttl_reaper(self):
        tok = self._pair_user("ttl_user")
        pc = self.base / "pc_ttl"
        pc.mkdir()
        (pc / "x.txt").write_text("ttl", encoding="utf-8")
        _, res, _ = self._push_dir(pc, tok)
        hid = res["handoff_id"]
        meta = self.api.handoffs.sandbox.read_meta(hid)
        meta["expires_at"] = time.time() - 10
        self.api.handoffs.sandbox.write_meta(hid, meta)
        reaped = self.api.handoffs.sandbox.reap_expired()
        self.assertIn(hid, reaped)
        self.assertFalse(self.api.handoffs.sandbox.handoff_dir(hid).exists())

    def test_14_syntax_and_frontend_check(self):
        r = subprocess.run([
            sys.executable, "-m", "py_compile",
            "main.py", "swades_daemon.py", "tui.py", "handoff_cli.py",
            "engine/handoff_pack.py", "engine/handoff_sandbox.py", "engine/handoff_auth.py",
        ], cwd=ROOT, capture_output=True, text=True)
        self.assertEqual(r.returncode, 0, r.stderr)

    def test_15_local_tui_login_free_and_push_prompts_login(self):
        old_rc = os.environ.get("SWADES_REMOTE_CONFIG")
        os.environ["SWADES_REMOTE_CONFIG"] = str(self.base / "nonexistent_remote.json")
        try:
            with self.assertRaises(RuntimeError) as ctx:
                handoff_cli.cmd_push(str(self.base))
            self.assertIn("login", str(ctx.exception).lower())
        finally:
            if old_rc is None:
                os.environ.pop("SWADES_REMOTE_CONFIG", None)
            else:
                os.environ["SWADES_REMOTE_CONFIG"] = old_rc


    def test_16_phone_born_workspace_list_pull_and_wipe(self):
        tok = self._pair_user("phone_user")
        ws = self.api.workspaces.create_workspace("phone_user", name="Phone App")
        (Path(ws["root"]) / "app.py").write_text("print('born on phone')\n", encoding="utf-8")

        lst_code, _, lst_raw = _req(f"{self.url}/v1/handoffs/workspaces", "GET", token=tok)
        self.assertEqual(lst_code, 200)
        wss = json.loads(lst_raw)["workspaces"]
        self.assertEqual(len(wss), 1)
        self.assertEqual(wss[0]["workspace_id"], ws["id"])
        self.assertEqual(wss[0]["kind"], "phone_workspace")

        pc_dir = self.base / "pc_fresh_from_phone"
        pc_dir.mkdir()
        old_rc = os.environ.get("SWADES_REMOTE_CONFIG")
        rc_path = self.base / "remote.json"
        rc_path.write_text(json.dumps({"server_url": self.url, "token": tok, "username": "phone_user", "device_name": "PC"}), encoding="utf-8")
        os.environ["SWADES_REMOTE_CONFIG"] = str(rc_path)
        try:
            res = handoff_cli.cmd_pull(str(pc_dir), workspace_id=ws["id"])
            self.assertIn("app.py", res["applied"])
            self.assertEqual((pc_dir / "app.py").read_text(), "print('born on phone')\n")
            # Auto-wiped from server
            _, _, lst2 = _req(f"{self.url}/v1/handoffs/workspaces", "GET", token=tok)
            self.assertEqual(json.loads(lst2)["workspaces"], [])
        finally:
            if old_rc is None:
                os.environ.pop("SWADES_REMOTE_CONFIG", None)
            else:
                os.environ["SWADES_REMOTE_CONFIG"] = old_rc


if __name__ == "__main__":
    unittest.main()
