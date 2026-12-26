import json
import sys
import tempfile
import threading
import time
import unittest
from dataclasses import replace
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import main as sw_main
from engine.runner import RunManager
from engine.workspaces import WorkspaceStore


def _say_msg(text):
    return {"stop_reason": "end_turn", "content": [{"type": "text", "text": text}]}


def _use_tool(tid, name, **kwargs):
    return {"stop_reason": "tool_use", "content": [{"type": "tool_use", "id": tid, "name": name, "input": kwargs}]}


class TestDynamicMultiAgent(unittest.TestCase):
    def test_01_dynamic_parallel_spawn_and_legacy_compat(self):
        with tempfile.TemporaryDirectory() as td:
            cfg = replace(sw_main.Config.load(llm=False, root=Path(td), home=Path(td) / ".h", plugins=False, skills=False), critic=False, parallel=4)
            host = sw_main.Host(cfg).load()
            hub = sw_main.AgentHub(emit_events=False)

            script = [
                # Master spawns 2 custom specialists in parallel
                {
                    "stop_reason": "tool_use",
                    "content": [
                        {
                            "type": "tool_use",
                            "id": "s1",
                            "name": "spawn",
                            "input": {
                                "task": "Inspect files",
                                "name": "Unknown Format Parser",
                                "role": "Protocol Reverse Engineer",
                                "mission": "Probe unknown payloads cleanly",
                                "read_only": True,
                            },
                        },
                        {
                            "type": "tool_use",
                            "id": "s2",
                            "name": "spawn",
                            "input": {
                                "task": "Audit math",
                                "name": "Tax Rounding Auditor",
                                "role": "Precision Reviewer",
                                "mission": "Check rounding invariants",
                                "read_only": True,
                            },
                        },
                    ],
                },
                # Legacy spawn(task) without name/role/mission
                _use_tool("s3", "spawn", task="Legacy check"),
                # Child 1, Child 2, Child 3 replies + Master final reply (thread-safe order via ScriptedLLM? Let's use custom LLM)
            ]

            class ParallelLLM:
                def send(self, system, schemas, msgs, tier):
                    sys_txt = system[0]["text"] if system else ""
                    if "Unknown Format Parser" in sys_txt:
                        return _say_msg("Parsed unknown format cleanly.")
                    if "Tax Rounding Auditor" in sys_txt:
                        return _say_msg("Rounding verified.")
                    if tier == "child":
                        return _say_msg("Legacy child ok.")
                    # Master turns
                    if len(msgs) == 1:
                        return script[0]
                    if len(msgs) == 3:
                        return script[1]
                    return _say_msg("All 3 subagents finished.")

            agent = sw_main.ReAct(cfg, ParallelLLM(), host.build(), host, hub=hub)
            out = agent.run("Coordinate dynamic specialists")
            self.assertIn("All 3 subagents finished", out)
            spawned = [e for e in hub.events if e["type"] == "agent_spawned"]
            names = [e["data"]["name"] for e in spawned]
            self.assertIn("Unknown Format Parser", names)
            self.assertIn("Tax Rounding Auditor", names)
            self.assertTrue(any(n.startswith("Agent #") for n in names))
            done_evs = [e for e in hub.events if e["type"] == "agent_done"]
            self.assertEqual(len(done_evs), 3)
            self.assertTrue(all(e["data"]["status"] == "completed" for e in done_evs))

    def test_02_live_steer_and_queue_inbox(self):
        with tempfile.TemporaryDirectory() as td:
            cfg = replace(sw_main.Config.load(llm=False, root=Path(td), home=Path(td) / ".h", plugins=False, skills=False), critic=False)
            host = sw_main.Host(cfg).load()
            hub = sw_main.AgentHub(emit_events=False)
            aid, _ = hub.register("root", name="Steerable Bot", role="Scout", task="Explore")

            seen_prompts = []

            class SteerLLM:
                def __init__(self):
                    self.step = 0

                def send(self, system, schemas, msgs, tier):
                    self.step += 1
                    seen_prompts.append(json.dumps(msgs))
                    if self.step == 1:
                        # While running step 1, deliver steer + queue
                        hub.post(aid, "Switch focus to CSV edge cases", mode="steer", from_id="user", from_name="User")
                        hub.post(aid, "Also summarize headers", mode="queue", from_id="user", from_name="User")
                        return _use_tool("t1", "find_files", path=".", pattern="*")
                    if self.step == 2:
                        return _say_msg("Steered work done.")
                    return _say_msg("Queued follow-up done.")

            child = sw_main.ReAct(cfg, SteerLLM(), host.build(), host, depth=1, hub=hub, agent_id=aid, agent_meta={"name": "Steerable Bot", "role": "Scout", "task": "Explore"})
            res = child.run("Explore")
            self.assertIn("Queued follow-up done", res)
            joined = "\n".join(seen_prompts)
            self.assertIn("[USER STEER]", joined)
            self.assertIn("Switch focus to CSV edge cases", joined)
            self.assertIn("[FOLLOW-UP QUEUED MESSAGE]", joined)
            self.assertIn("Also summarize headers", joined)

    def test_03_runner_agent_events_persistence_and_concurrent_workspaces(self):
        with tempfile.TemporaryDirectory() as td:
            eng_home = Path(td) / "engine"
            ws_mgr = WorkspaceStore(eng_home)
            runner = RunManager(ws_mgr, ROOT / "main.py")

            ws1 = ws_mgr.create_workspace("owner1", name="Alpha")
            ws2 = ws_mgr.create_workspace("owner1", name="Beta")

            # Simulate structured agent events from a run
            run1 = {
                "id": "run_alpha_1",
                "owner_id": "owner1",
                "workspace_id": ws1["id"],
                "events_path": str(runner._events_path(ws1["home"], "run_alpha_1")),
                "status": "running",
            }
            runner._save_run(run1)
            runner._handle_agent_event(run1, ws1, "agent_spawned", {"agent_id": "ag_1_abc", "parent_id": "root", "name": "Alpha Scout", "role": "Analyst", "task": "Check A"})
            runner._handle_agent_event(run1, ws1, "agent_chunk", {"agent_id": "ag_1_abc", "stream": "assistant", "text": "Checking A now"})
            runner._handle_agent_event(run1, ws1, "agent_done", {"agent_id": "ag_1_abc", "status": "completed", "summary": "Done A", "duration_ms": 120})

            ags = runner.list_agents("owner1", ws1["id"])
            self.assertEqual(len(ags), 1)
            self.assertEqual(ags[0]["name"], "Alpha Scout")
            self.assertEqual(ags[0]["status"], "completed")

            detail = runner.get_agent("owner1", ws1["id"], "ag_1_abc")
            self.assertEqual(detail["unread_count"], 0)
            self.assertEqual(len(detail["transcript"]), 3)

            # Verify two different workspaces can acquire run locks concurrently without blocking
            w1, rel1 = runner._acquire_ws_run_lock("owner1", ws1["id"])
            w2, rel2 = runner._acquire_ws_run_lock("owner1", ws2["id"])
            try:
                self.assertNotEqual(w1["id"], w2["id"])
            finally:
                rel2()
                rel1()


if __name__ == "__main__":
    unittest.main()
