import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import main
import handoff_cli as hc


class TestHandoffPlugin(unittest.TestCase):
    def test_host_loads_handoff_tool_and_prompt(self):
        with tempfile.TemporaryDirectory() as d:
            p = Path(d)
            cfg = main.Config.load(llm=False, root=p / "ws", home=p / "hm")
            host = main.Host(cfg).load()
            built = host.build()
            self.assertIn("handoff", built.tools)
            self.assertIn("handoff(action=", built.prompt)

    def test_blocks_when_inside_daemon(self):
        with tempfile.TemporaryDirectory() as d:
            p = Path(d)
            cfg = main.Config.load(llm=False, root=p / "ws", home=p / "hm")
            built = main.Host(cfg).load().build()
            with patch.dict(os.environ, {"SWADES_ENGINE_HOME": "/tmp/eng"}, clear=False):
                os.environ.pop("SWADES_ALLOW_SERVER_HANDOFF", None)
                with self.assertRaises(main.ToolError):
                    built.tools["handoff"].fn({"action": "list"})

    def test_handoff_list_push_pull_delegate_to_cli(self):
        with tempfile.TemporaryDirectory() as d:
            p = Path(d)
            cfg = main.Config.load(llm=False, root=p / "ws", home=p / "hm")
            built = main.Host(cfg).load().build()
            fn = built.tools["handoff"].fn
            with patch.dict(os.environ, {"AGENT_ROOT": str(p / "ws")}, clear=False):
                os.environ.pop("SWADES_ENGINE_HOME", None)
                with patch("handoff_cli.cmd_list", return_value=[{"workspace_id": "w1"}]) as m_list:
                    out = json.loads(fn({"action": "list"}))
                    m_list.assert_called_once()
                    self.assertEqual(out["workspaces"][0]["workspace_id"], "w1")
                with patch("handoff_cli.cmd_push", return_value={"handoff_id": "hf_1"}) as m_push:
                    out = json.loads(fn({"action": "push"}))
                    m_push.assert_called_once()
                    self.assertEqual(out["pushed"]["handoff_id"], "hf_1")
                with patch("handoff_cli.cmd_pull", return_value={"applied": ["a.py"], "deleted": [], "conflicts": []}) as m_pull:
                    out = json.loads(fn({"action": "pull", "workspace_id": "w1"}))
                    m_pull.assert_called_once()
                    self.assertEqual(out["pulled"]["applied"], ["a.py"])

    def test_cmd_resolve_keep_remote_and_local(self):
        with tempfile.TemporaryDirectory() as d:
            p = Path(d)
            (p / "app.py").write_text("local\n")
            (p / "app.py.swades-remote").write_text("remote\n")
            res = hc.cmd_resolve(d, choice="keep-remote")
            self.assertEqual(res, {"resolved": 1, "remaining": 0})
            self.assertEqual((p / "app.py").read_text(), "remote\n")
            self.assertFalse((p / "app.py.swades-remote").exists())

            (p / "b.py").write_text("local_b\n")
            (p / "b.py.swades-remote").write_text("remote_b\n")
            res2 = hc.cmd_resolve(d, choice="keep-local")
            self.assertEqual(res2, {"resolved": 1, "remaining": 0})
            self.assertEqual((p / "b.py").read_text(), "local_b\n")
            self.assertFalse((p / "b.py.swades-remote").exists())


if __name__ == "__main__":
    unittest.main()
