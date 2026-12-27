"""Unit tests for zero-friction TUI onboarding, zero-arg /login, command bar wrapping, and unified CLI."""

import io
import os
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from dataclasses import replace
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import handoff_cli
import main as sw_main
import tui


class TestTuiOnboarding(unittest.TestCase):
    def test_01_autodetect_picks_default_model_with_groq_key(self):
        with tempfile.TemporaryDirectory() as td:
            cfg = sw_main.Config.load(llm=False, root=Path(td), home=Path(td) / ".h", plugins=False, skills=False)
            cfg = replace(cfg, key="", model="")
            with mock.patch.dict(os.environ, {"GROQ_API_KEY": "gsk_test_123"}, clear=False):
                detected = tui.auto_detect_provider(cfg, replace, probe_ollama=False)
            self.assertEqual(detected.provider, "groq")
            self.assertEqual(detected.key, "gsk_test_123")
            self.assertTrue(bool(detected.model))
            self.assertNotEqual(detected.model, "(unset)")

    def test_02_zero_arg_login_prompts_with_default_url(self):
        buf = io.StringIO()
        with mock.patch("builtins.input", return_value="") as m_in, \
             mock.patch("handoff_cli._http_json", side_effect=[
                 (200, {"device_code": "dc_1", "user_code": "ABCD-1234", "verification_url": "http://127.0.0.1:6081/?device_code=ABCD-1234", "interval": 0, "expires_in": 10}),
                 (200, {"status": "approved", "token": "swd_tok", "username": "soham"}),
             ]), \
             mock.patch("handoff_cli.load_remote_config", return_value=None), \
             mock.patch("handoff_cli.save_remote_config") as m_save, \
             mock.patch("handoff_cli.webbrowser.open"), \
             redirect_stdout(buf):
            rc = handoff_cli.cmd_login(None, None)
        self.assertEqual(rc, 0)
        prompt_str = m_in.call_args[0][0]
        self.assertIn("Server URL [Enter for default:", prompt_str)
        self.assertNotIn("Usage:", buf.getvalue())
        self.assertIn("Connected as @soham", buf.getvalue())
        m_save.assert_called_once()

    def test_03_command_bar_wraps_without_midword_splits(self):
        for width in (80, 50, 40):
            bar = tui.format_command_bar(width)
            for cmd in tui.ESSENTIAL_CMDS:
                self.assertIn(cmd, bar)
            for line in bar.splitlines():
                self.assertLessEqual(len(line), width)

    def test_04_unified_main_cli_routes_login_and_handoff(self):
        for sub in ("handoff", "login"):
            r = subprocess.run([sys.executable, str(ROOT / "main.py"), sub, "--help"], capture_output=True, text=True)
            self.assertEqual(r.returncode, 0, r.stderr)
            self.assertIn(sub, r.stdout.lower())


if __name__ == "__main__":
    unittest.main()
