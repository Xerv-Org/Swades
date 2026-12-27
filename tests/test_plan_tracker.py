"""Comprehensive offline verification for unified Swades PlanStore, ReAct plan_task, SSE/REST, Handoff, and TUI."""

import http.server
import json
import os
import socketserver
import subprocess
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from dataclasses import replace
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import main as sw_main
import tui
from engine.api import EngineAPI
from engine.handoff_pack import apply_pull_to_pc, pack_delta_bundle, pack_workspace, unpack_to_sandbox
from engine.plan_state import PlanStore
from engine.runner import RunManager
from engine.workspaces import WorkspaceStore


class _Srv(socketserver.ThreadingMixIn, http.server.HTTPServer):
    daemon_threads = True


def _req(url, method="GET", token="", body=None):
    hdrs = {"Accept": "application/json"}
    if token:
        hdrs["Authorization"] = f"Bearer {token}"
    data = None
    if body is not None:
        hdrs["Content-Type"] = "application/json"
        data = json.dumps(body).encode("utf-8")
    r = urllib.request.Request(url, data=data, headers=hdrs, method=method)
    with urllib.request.urlopen(r, timeout=10) as resp:
        return resp.status, json.loads(resp.read().decode("utf-8") or "{}")


class TestPlanTracker(unittest.TestCase):
    def test_01_planstore_lifecycle_and_revise_preserves_timestamps(self):
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "plan.json"
            events = []
            store = PlanStore(p, on_change=lambda d, ct: events.append((ct, d["status"] if d else None)))
            plan = store.set_plan(["Step A", "Step B", "Step C"], title="Build", start_first=True)
            self.assertEqual(plan["steps"][0]["status"], "in_progress")
            self.assertIsNotNone(plan["steps"][0]["started_at"])

            plan = store.update_step("s1", "completed")
            ts_done = plan["steps"][0]["completed_at"]
            self.assertIsNotNone(ts_done)

            plan = store.update_step(2, "failed", detail="Missing dep", subagent_id="ag_1")
            self.assertEqual(plan["steps"][1]["detail"], "Missing dep")
            self.assertEqual(plan["steps"][1]["subagent_id"], "ag_1")

            # Revise preserves Step A's completed timestamp
            rev = store.revise_plan(["Step A", "Step B Fixed", "Step D"])
            self.assertEqual(rev["steps"][0]["status"], "completed")
            self.assertEqual(rev["steps"][0]["completed_at"], ts_done)
            self.assertEqual(rev["steps"][1]["status"], "pending")

            # Reload from disk
            reloaded = PlanStore(p).get_plan()
            self.assertEqual(len(reloaded["steps"]), 3)
            self.assertEqual(reloaded["steps"][0]["completed_at"], ts_done)

            store.clear_plan()
            self.assertIsNone(store.get_plan())
            self.assertEqual(events[-1][0], "clear")

    def test_02_thread_safety_parallel_updates(self):
        with tempfile.TemporaryDirectory() as td:
            store = PlanStore(Path(td) / "plan.json")
            store.set_plan([f"Task {i}" for i in range(1, 9)])
            errs = []

            def worker(idx):
                try:
                    store.update_step(idx, "in_progress", subagent_id=f"ag_{idx}")
                    store.update_step(idx, "completed")
                except Exception as exc:
                    errs.append(exc)

            threads = [threading.Thread(target=worker, args=(i,)) for i in range(1, 9)]
            for t in threads:
                t.start()
            for t in threads:
                t.join()
            self.assertEqual(errs, [])
            final = store.get_plan()
            self.assertEqual(final["status"], "completed")
            self.assertTrue(all(s["status"] == "completed" for s in final["steps"]))

    def test_03_react_plan_task_tool_integration(self):
        with tempfile.TemporaryDirectory() as td:
            cfg = replace(sw_main.Config.load(llm=False, root=Path(td), home=Path(td) / ".h", plugins=False, skills=False), critic=False)
            host = sw_main.Host(cfg).load()
            hub = sw_main.AgentHub(emit_events=False)

            class PlanLLM:
                def __init__(self):
                    self.turn = 0

                def send(self, system, schemas, msgs, tier):
                    self.turn += 1
                    if self.turn == 1:
                        return {
                            "stop_reason": "tool_use",
                            "content": [{
                                "type": "tool_use", "id": "p1", "name": "plan_task",
                                "input": {"action": "create", "steps": ["Init", "Verify"], "start_first": True},
                            }],
                        }
                    if self.turn == 2:
                        return {
                            "stop_reason": "tool_use",
                            "content": [
                                {"type": "tool_use", "id": "p2", "name": "plan_task", "input": {"action": "update", "step_id": "s1", "status": "completed"}},
                                {"type": "tool_use", "id": "p3", "name": "plan_task", "input": {"action": "update", "step_id": "s2", "status": "completed"}},
                            ],
                        }
                    return {"stop_reason": "end_turn", "content": [{"type": "text", "text": "All planned steps done."}]}

            agent = sw_main.ReAct(cfg, PlanLLM(), host.build(), host, hub=hub)
            out = agent.run("Execute a 2-step plan")
            self.assertIn("All planned steps done", out)
            plan_evs = [e for e in hub.events if e["type"] == "plan_updated"]
            self.assertGreaterEqual(len(plan_evs), 2)
            saved = PlanStore(cfg.home / "plan.json").get_plan()
            self.assertEqual(saved["status"], "completed")

    def test_04_rest_and_sse_plan_parity(self):
        old_tok, old_cloud = os.environ.get("SWADES_API_TOKEN"), os.environ.get("SWADES_CLOUD_MODE")
        os.environ["SWADES_API_TOKEN"] = "plan_tok"
        os.environ["SWADES_CLOUD_MODE"] = "1"
        with tempfile.TemporaryDirectory() as td:
            ws_store = WorkspaceStore(ROOT, engine_home=Path(td) / "eng")
            runner = RunManager(ws_store, ROOT / "main.py")
            api = EngineAPI(ws_store, runner)

            class H(http.server.BaseHTTPRequestHandler):
                def log_message(self, *args):
                    pass

                def do_GET(self):
                    api.handle(self, "GET", self.path)

                def do_DELETE(self):
                    api.handle(self, "DELETE", self.path)

            srv = _Srv(("127.0.0.1", 0), H)
            threading.Thread(target=srv.serve_forever, daemon=True).start()
            url = f"http://127.0.0.1:{srv.server_port}"
            try:
                ws = ws_store.create_workspace("default", name="PlanWS")
                ps = PlanStore(Path(ws["home"]) / "plan.json")
                ps.set_plan(["Step 1", "Step 2"], start_first=True)

                c1, d1 = _req(f"{url}/v1/workspaces/{ws['id']}", token="plan_tok")
                self.assertEqual(c1, 200)
                self.assertEqual(d1["plan"]["steps"][0]["status"], "in_progress")

                c2, d2 = _req(f"{url}/v1/workspaces/{ws['id']}/plan", token="plan_tok")
                self.assertEqual(c2, 200)
                self.assertEqual(len(d2["plan"]["steps"]), 2)

                c3, d3 = _req(f"{url}/v1/workspaces/{ws['id']}/plan", "DELETE", token="plan_tok")
                self.assertEqual(c3, 200)
                self.assertIsNone(d3["plan"])
            finally:
                srv.shutdown()
                srv.server_close()
                if old_tok is None:
                    os.environ.pop("SWADES_API_TOKEN", None)
                else:
                    os.environ["SWADES_API_TOKEN"] = old_tok
                if old_cloud is None:
                    os.environ.pop("SWADES_CLOUD_MODE", None)
                else:
                    os.environ["SWADES_CLOUD_MODE"] = old_cloud

    def test_05_handoff_plan_continuity(self):
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            pc_repo, pc_state = base / "pc_repo", base / "pc_state"
            srv_repo, srv_state = base / "srv_repo", base / "srv_state"
            pc_repo.mkdir()
            (pc_repo / "a.txt").write_text("hi\n", encoding="utf-8")

            pc_plan = PlanStore(pc_state / "plan.json")
            pc_plan.set_plan([f"Step {i}" for i in range(1, 6)], start_first=True)
            pc_plan.update_step("s1", "completed")
            pc_plan.update_step("s2", "in_progress")

            push_tar = base / "push.tar.gz"
            pack_workspace(pc_repo, push_tar, state_dir=pc_state)
            manifest = unpack_to_sandbox(push_tar, srv_repo, state_dest=srv_state)

            # Mutate plan on server
            srv_plan = PlanStore(srv_state / "plan.json")
            srv_plan.update_step("s2", "completed")
            srv_plan.update_step("s3", "in_progress")

            pull_tar = base / "pull.tar.gz"
            pack_delta_bundle(srv_repo, manifest["base_snapshot_hashes"], pull_tar, state_dir=srv_state)
            apply_pull_to_pc(pc_repo, pull_tar, local_state_dir=pc_state)

            restored = PlanStore(pc_state / "plan.json").get_plan()
            self.assertEqual([s["status"] for s in restored["steps"]], ["completed", "completed", "in_progress", "pending", "pending"])

    def test_06_tui_render_plan_box_widths(self):
        with tempfile.TemporaryDirectory() as td:
            ps = PlanStore(Path(td) / "plan.json")
            p = ps.set_plan(["Create project and test LaTeX macros", "Author Part 1 reactions", "Compile PDF"], start_first=True)
            ps.update_step("s1", "completed")
            ps.update_step("s2", "in_progress")
            p = ps.update_step("s3", "failed", detail="pdflatex missing")
            for w in (60, 100):
                out = tui.render_plan_box(p, term_width=w)
                self.assertIn("Create project", out)
                self.assertIn("Author Part 1", out)
                self.assertIn("pdflatex missing", out)


if __name__ == "__main__":
    unittest.main()
