import base64
import json
import shutil
import subprocess
from pathlib import Path
from urllib.parse import urlparse

from plugins.browser_mcp.policy import scrub_secrets
from plugins.browser_mcp.vision import capture_screenshot, norm_to_px


def _clip(text, limit):
    s = str(text or "")
    return s if len(s) <= limit else s[:limit] + "\n...[truncated]"


class ArtifactStore:
    def __init__(self, base_dir, session="default"):
        self.dir = Path(base_dir) / "artifacts" / str(session or "default")
        self.dir.mkdir(parents=True, exist_ok=True)
        self.items = []

    def save_bytes(self, name, data):
        safe = Path(str(name)).name
        path = self.dir / safe
        path.write_bytes(data)
        self.items.append(str(path))
        return str(path)

    def save_text(self, name, text):
        return self.save_bytes(name, str(text).encode("utf-8", "replace"))


class BrowserActions:
    def __init__(self, pool, policy, hud=None, artifacts=None, approval_cb=None):
        self.pool = pool
        self.policy = policy
        self.hud = hud
        self.artifacts = artifacts
        self.approval_cb = approval_cb

    def _require_url(self, url, kind="execute"):
        verdict = self.policy.evaluate_url(url, kind=kind, check_dns=True)
        if verdict == "deny":
            raise PermissionError(f"blocked by policy ({kind}): {url}")
        if verdict == "ask":
            if not self.approval_cb:
                raise PermissionError(f"approval required for {kind}: {url}")
            if not self.approval_cb(kind, url, self.policy.target_key(url)):
                raise PermissionError(f"user denied {kind}: {url}")

    def navigate(self, page_id, url="", nav_type="url", ignore_cache=False, timeout=None):
        if nav_type == "url":
            self._require_url(url, "execute")
        if self.hud:
            label = urlparse(url).netloc or url or nav_type
            self.hud.status(page_id, f"Opening {label}", "pointer")
        args = {"type": nav_type}
        if nav_type == "url":
            args["url"] = url
        if ignore_cache:
            args["ignoreCache"] = True
        if timeout is not None:
            args["timeout"] = int(timeout)
        res = self.pool.call_on_page(page_id, "navigate_page", args)
        pages = self.pool.list_pages()
        current = next((p.get("url", "") for p in pages if p.get("id") == page_id), "")
        if current and current != "about:blank":
            if nav_type != "url" or self.policy.target_key(current) != self.policy.target_key(url):
                try:
                    self._require_url(current, "execute")
                except PermissionError:
                    self.pool.call_on_page(page_id, "navigate_page", {"type": "url", "url": "about:blank"})
                    raise
        if self.hud:
            self.hud.inject(page_id)
        return res

    def snapshot(self, page_id, selector="", verbose=False, file_path=""):
        args = {"verbose": bool(verbose)}
        if selector:
            args["selector"] = selector
        if file_path:
            args["filePath"] = str(file_path)
        return self.pool.call_on_page(page_id, "take_snapshot", args)

    def screenshot(self, page_id, uid="", full_page=False, fmt="webp", quality=80, file_path=""):
        return capture_screenshot(
            self.pool, page_id, hud=self.hud, uid=uid, full_page=full_page, fmt=fmt, quality=quality, file_path=file_path
        )

    def click(self, page_id, uid, dbl_click=False, include_snapshot=False, reason="Clicking"):
        if self.hud:
            self.hud.move_to_uid(page_id, uid, reason, "pointer", click_fx=True)
        return self.pool.call_on_page(
            page_id,
            "click",
            {"uid": uid, "dblClick": bool(dbl_click), "includeSnapshot": bool(include_snapshot)},
        )

    def click_at(self, page_id, nx, ny, width, height, dbl_click=False, reason="Clicking"):
        px, py = norm_to_px(nx, ny, width, height)
        if self.hud:
            self.hud.move_xy(page_id, px, py, reason, "pointer", click_fx=True)
        if "click_at" in self.pool.client.tools:
            return self.pool.call_on_page(page_id, "click_at", {"x": px, "y": py, "dblClick": bool(dbl_click)})
        if "evaluate_script" not in self.pool.client.tools:
            raise RuntimeError("click_at unavailable")
        return self.pool.call_on_page(
            page_id,
            "evaluate_script",
            {"function": f"() => {{ const el = document.elementFromPoint({px}, {py}); if (el) el.click(); return !!el; }}"},
        )

    def hover(self, page_id, uid, include_snapshot=False, reason="Hovering"):
        if self.hud:
            self.hud.move_to_uid(page_id, uid, reason, "pointer", click_fx=False)
        return self.pool.call_on_page(page_id, "hover", {"uid": uid, "includeSnapshot": bool(include_snapshot)})

    def drag(self, page_id, from_uid, to_uid, include_snapshot=False, reason="Dragging"):
        if self.hud:
            self.hud.move_to_uid(page_id, from_uid, reason, "drag", click_fx=False)
        return self.pool.call_on_page(
            page_id,
            "drag",
            {"from_uid": from_uid, "to_uid": to_uid, "includeSnapshot": bool(include_snapshot)},
        )

    def fill(self, page_id, uid, value, include_snapshot=False, reason="Typing"):
        if self.hud:
            self.hud.move_to_uid(page_id, uid, reason, "type", click_fx=True)
        return self.pool.call_on_page(
            page_id,
            "fill",
            {"uid": uid, "value": str(value), "includeSnapshot": bool(include_snapshot)},
        )

    def fill_form(self, page_id, elements, include_snapshot=False, reason="Filling form"):
        if self.hud and elements:
            self.hud.move_to_uid(page_id, elements[0]["uid"], reason, "type", click_fx=True)
        return self.pool.call_on_page(
            page_id,
            "fill_form",
            {"elements": elements, "includeSnapshot": bool(include_snapshot)},
        )

    def type_text(self, page_id, text, submit_key=""):
        if self.hud:
            self.hud.status(page_id, "Typing…", "type")
        args = {"text": str(text)}
        if submit_key:
            args["submitKey"] = submit_key
        return self.pool.call_on_page(page_id, "type_text", args)

    def press_key(self, page_id, key, include_snapshot=False):
        return self.pool.call_on_page(
            page_id, "press_key", {"key": str(key), "includeSnapshot": bool(include_snapshot)}
        )

    def scroll(self, page_id, dy=480, dx=0):
        if self.hud:
            self.hud.status(page_id, "Scrolling…", "scroll")
        if "evaluate_script" in self.pool.client.tools:
            return self.pool.call_on_page(
                page_id,
                "evaluate_script",
                {"function": f"() => {{ window.scrollBy({int(dx)}, {int(dy)}); return [window.scrollX, window.scrollY]; }}"},
            )
        return self.press_key(page_id, "PageDown" if int(dy) >= 0 else "PageUp")

    def handle_dialog(self, page_id, action="accept", prompt_text=""):
        args = {"action": action}
        if prompt_text:
            args["promptText"] = prompt_text
        return self.pool.call_on_page(page_id, "handle_dialog", args)

    def upload_file(self, page_id, uid, file_paths):
        resolved = self.policy.validate_upload(file_paths)
        names = ", ".join(p.name for p in resolved)
        if not self.approval_cb or not self.approval_cb("upload_file", names, names):
            raise PermissionError(f"user denied file upload: {names}")
        return self.pool.call_on_page(
            page_id,
            "upload_file",
            {"uid": uid, "filePaths": [str(p) for p in resolved]},
        )

    def wait_for(self, page_id, text, visible=True, timeout=10000):
        texts = [text] if isinstance(text, str) else list(text)
        return self.pool.call_on_page(
            page_id, "wait_for", {"text": texts, "visible": bool(visible), "timeout": int(timeout)}
        )

    def evaluate_script(self, page_id, function, args=None, wait_for_stable_dom=True):
        payload = {"function": function, "waitForStableDom": bool(wait_for_stable_dom)}
        if args:
            payload["args"] = args
        return self.pool.call_on_page(page_id, "evaluate_script", payload)

    def console_messages(self, page_id, types=None, max_chars=4000):
        args = {}
        if types:
            args["types"] = list(types)
        res = self.pool.call_on_page(page_id, "list_console_messages", args)
        return _clip(scrub_secrets(res.get("text") or ""), max_chars)

    def network_requests(self, page_id, max_chars=4000):
        res = self.pool.call_on_page(page_id, "list_network_requests", {})
        return _clip(scrub_secrets(res.get("text") or ""), max_chars)

    def console_detail(self, page_id, msgid, max_chars=4000):
        res = self.pool.call_on_page(page_id, "get_console_message", {"msgid": int(msgid)})
        return _clip(scrub_secrets(res.get("text") or ""), max_chars)

    def network_detail(self, page_id, reqid, max_chars=4000):
        res = self.pool.call_on_page(page_id, "get_network_request", {"reqid": int(reqid)})
        return _clip(scrub_secrets(res.get("text") or ""), max_chars)

    def emulate(self, page_id, width=None, height=None, network=None, cpu=None, color_scheme=None, headers=None):
        out = []
        if width and height:
            out.append(self.pool.call_on_page(page_id, "resize_page", {"width": int(width), "height": int(height)})["text"])
        args = {}
        if network is not None:
            args["networkConditions"] = network
        if cpu is not None:
            args["cpuThrottlingRate"] = int(cpu)
        if color_scheme is not None:
            args["colorScheme"] = color_scheme
        if headers is not None:
            args["extraHttpHeaders"] = headers
        if args and "emulate" in self.pool.client.tools:
            out.append(self.pool.call_on_page(page_id, "emulate", args)["text"])
        return "\n".join(x for x in out if x) or "emulated"

    def perf_start(self, page_id, reload=True, auto_stop=False):
        return self.pool.call_on_page(page_id, "performance_start_trace", {"reload": bool(reload), "autoStop": bool(auto_stop)})

    def perf_stop(self, page_id, file_path=""):
        args = {"filePath": str(file_path)} if file_path else {}
        return self.pool.call_on_page(page_id, "performance_stop_trace", args)

    def perf_insight(self, page_id, insight_set_id, insight_name):
        return self.pool.call_on_page(
            page_id,
            "performance_analyze_insight",
            {"insightSetId": insight_set_id, "insightName": insight_name},
        )

    def lighthouse(self, page_id, mode="navigation"):
        return self.pool.call_on_page(page_id, "lighthouse_audit", {"mode": mode})

    def webauthn(self, page_id, args):
        return self.pool.call_on_page(page_id, "configure_webauthn", args)

    def third_party_tools(self, page_id, tool_name="", args=None):
        if not tool_name:
            return self.pool.call_on_page(page_id, "list_3p_developer_tools", {})
        return self.pool.call_on_page(
            page_id, "execute_3p_developer_tool", {"toolName": tool_name, "arguments": args or {}}
        )

    def screencast_start(self, page_id):
        if "screencast_start" in self.pool.client.tools:
            return self.pool.call_on_page(page_id, "screencast_start", {})
        return {"text": "screencast_start unavailable"}

    def screencast_stop(self, page_id, out_name="recording.webm"):
        if "screencast_stop" in self.pool.client.tools:
            return self.pool.call_on_page(page_id, "screencast_stop", {})
        return {"text": "screencast_stop unavailable"}

    def encode_frames_video(self, frame_paths, out_path, fps=10):
        ffmpeg = shutil.which("ffmpeg")
        if not ffmpeg or not frame_paths:
            return ""
        list_file = Path(out_path).with_suffix(".txt")
        lines = []
        for fp in frame_paths:
            escaped = str(Path(fp).resolve()).replace("'", "'\\''")
            lines.append(f"file '{escaped}'")
            lines.append(f"duration {1.0 / max(1, int(fps)):.3f}")
        list_file.write_text("\n".join(lines) + "\n", encoding="utf-8")
        try:
            subprocess.run(
                [ffmpeg, "-y", "-f", "concat", "-safe", "0", "-i", str(list_file), "-pix_fmt", "yuv420p", str(out_path)],
                capture_output=True,
                timeout=30,
                check=True,
            )
            return str(out_path)
        except Exception:
            return ""
        finally:
            list_file.unlink(missing_ok=True)
