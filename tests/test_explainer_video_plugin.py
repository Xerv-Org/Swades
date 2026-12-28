import json
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import main
from plugins import explainer_video as ev


class TestExplainerVideoPlugin(unittest.TestCase):
    def test_unit_normalizer_and_html_validator(self):
        self.assertEqual(ev.normalize_narration("Hello **world** https://x.com"), "Hello world")
        ok1, _ = ev.validate_scene_html("<html><script>window.__SEEK__=()=>{}</script></html>")
        self.assertTrue(ok1)
        ok2, _ = ev.validate_scene_html('<img src="https://evil.com/x.png"><script>window.__SEEK__=()=>{}</script>')
        self.assertFalse(ok2)
        ok3, _ = ev.validate_scene_html("<html><body>no seek</body></html>")
        self.assertFalse(ok3)

    def test_host_loads_plugin_tool(self):
        with tempfile.TemporaryDirectory() as d:
            p = Path(d)
            cfg = main.Config.load(llm=False, root=p / "ws", home=p / "hm")
            built = main.Host(cfg).load().build()
            self.assertIn("render_explainer_video", built.tools)

    def test_e2e_render_real_mp4_with_playwright_and_ffmpeg(self):
        if not shutil.which("ffmpeg") or not shutil.which("ffprobe"):
            self.skipTest("ffmpeg/ffprobe not installed")
        try:
            import playwright  # noqa: F401
        except ImportError:
            self.skipTest("playwright not installed")

        with tempfile.TemporaryDirectory() as d:
            p = Path(d)
            ws = p / "ws"
            ws.mkdir()
            cfg = main.Config.load(llm=False, root=ws, home=p / "hm")
            built = main.Host(cfg).load().build()
            fn = built.tools["render_explainer_video"].fn

            with patch.dict("os.environ", {"AGENT_ROOT": str(ws)}, clear=False):
                out = json.loads(fn({
                    "title": "Test Explainer",
                    "aspect_ratio": "16:9",
                    "fps": 15,
                    "output_path": "demo.mp4",
                    "scenes": [
                        {"title": "Scene One", "narration": "First scene explains Swades.", "bullets": ["Fast", "Local"], "min_duration_sec": 2.0},
                        {"title": "Scene Two", "narration": "Second scene wraps up.", "bullets": ["Simple", "Safe"], "min_duration_sec": 2.0},
                    ],
                }))

            self.assertTrue(out["ok"])
            mp4 = ws / "demo.mp4"
            self.assertTrue(mp4.is_file())
            self.assertGreater(out["duration_sec"], 3.5)
            probe = json.loads(subprocess.check_output(
                ["ffprobe", "-v", "error", "-show_streams", "-show_format", "-of", "json", str(mp4)],
                text=True,
            ))
            codecs = {s["codec_type"]: s["codec_name"] for s in probe["streams"]}
            self.assertEqual(codecs.get("video"), "h264")
            self.assertEqual(codecs.get("audio"), "aac")

    def test_e2e_ffmpeg_native_fallback_without_playwright(self):
        if not shutil.which("ffmpeg") or not shutil.which("ffprobe"):
            self.skipTest("ffmpeg/ffprobe not installed")
        with tempfile.TemporaryDirectory() as d:
            p = Path(d)
            ws = p / "ws"
            ws.mkdir()
            cfg = main.Config.load(llm=False, root=ws, home=p / "hm")
            built = main.Host(cfg).load().build()
            fn = built.tools["render_explainer_video"].fn
            with patch.dict("os.environ", {"AGENT_ROOT": str(ws), "SWADES_VIDEO_RENDERER": "ffmpeg"}, clear=False):
                out = json.loads(fn({
                    "title": "Phone Render",
                    "aspect_ratio": "16:9",
                    "fps": 15,
                    "output_path": "phone.mp4",
                    "scenes": [
                        {"title": "Phone Scene", "narration": "Rendered without browser.", "bullets": ["FFmpeg", "TTS"], "min_duration_sec": 2.0},
                    ],
                }))
            self.assertTrue(out["ok"])
            self.assertEqual(out["renderer"], "ffmpeg_native")
            self.assertTrue((ws / "phone.mp4").is_file())


if __name__ == "__main__":
    unittest.main()
