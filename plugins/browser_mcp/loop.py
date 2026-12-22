import base64
import threading
from dataclasses import dataclass

from plugins.browser_mcp.client import McpError
from plugins.browser_mcp.vision import (
    evict_old_images,
    mask_screenshot_iframes,
    mask_snapshot,
    parse_snapshot,
    query_visual_overlays,
    render_offscreen_som,
    should_escalate_vision,
    snapshot_state_hash,
)


class QuotaExhaustedError(Exception):
    pass


@dataclass
class BudgetConfig:
    max_steps: int = 20
    max_model_calls: int = 25
    max_tool_calls: int = 60


class BrowserSubagent:
    def __init__(self, pool, actions, hud=None, artifacts=None, vlm_caller=None, stop_event=None, budget=None, model_name="gemini-flash"):
        self.pool = pool
        self.actions = actions
        self.hud = hud
        self.artifacts = artifacts
        self.vlm_caller = vlm_caller
        self.stop_event = stop_event or threading.Event()
        self.budget = budget or BudgetConfig()
        self.model_name = model_name
        self.messages = []
        self.history = []
        self.model_calls = 0
        self.tool_calls = 0

    def _stopped_result(self, page_id):
        if self.hud:
            self.hud.destroy(page_id)
        return {
            "status": "user_took_over",
            "label": "Browser: you took over",
            "page_id": page_id,
            "history": list(self.history),
            "artifacts": list(self.artifacts.items) if self.artifacts else [],
        }

    @staticmethod
    def _is_quota_error(exc):
        msg = str(exc).lower()
        return any(k in msg for k in ("429", "quota", "rate limit", "resource exhausted", "insufficient_quota", "401", "403"))

    def run(self, goal, start_url="", page_id=None, background=True):
        if self.vlm_caller is None:
            raise ValueError("vlm_caller is required")
        if page_id is None:
            page_id, _ = self.pool.new_page("about:blank", background=background)
        else:
            self.pool.select_page(page_id, bring_to_front=False)
        if start_url:
            self.actions.navigate(page_id, start_url)
        elif self.hud:
            self.hud.inject(page_id)

        last_hash = None
        same_hash_count = 0
        post_nav = bool(start_url)
        last_action_mutated = False

        for step in range(self.budget.max_steps):
            if self.stop_event.is_set():
                return self._stopped_result(page_id)
            if self.model_calls >= self.budget.max_model_calls:
                return self._finish(page_id, "budget_exceeded", "max_model_calls exceeded")

            dialog_blocked = False
            try:
                snap_res = self.actions.snapshot(page_id)
                raw_snap = snap_res.get("text") or ""
            except McpError as exc:
                if "dialog" in str(exc).lower():
                    dialog_blocked = True
                    raw_snap = "[BLOCKED BY OPEN JS DIALOG: call handle_dialog(accept|dismiss)]"
                else:
                    raise
            masked_snap = mask_snapshot(raw_snap)
            parsed = parse_snapshot(masked_snap)

            pages = self.pool.list_pages()
            cur_url = next((p.get("url", "") for p in pages if p.get("id") == page_id), start_url or "")
            console_txt = self.actions.console_messages(page_id)
            net_txt = self.actions.network_requests(page_id)
            err_lines = sum(1 for ln in console_txt.splitlines() if "error" in ln.lower())

            cur_hash = snapshot_state_hash(cur_url, masked_snap, err_lines)
            if last_action_mutated and cur_hash == last_hash:
                same_hash_count += 1
                self.history.append("SYSTEM_WARNING: Zero DOM mutation on last action; escalating to visual frame.")
            else:
                same_hash_count = 0
            last_hash = cur_hash

            need_vision = False if dialog_blocked else should_escalate_vision(
                step=step,
                goal=goal,
                parsed_snap=parsed,
                post_nav=post_nav,
                stuck_count=same_hash_count,
            )
            post_nav = False

            images = []
            if need_vision:
                shot = self.actions.screenshot(page_id)
                raw_imgs = shot.get("images") or []
                if raw_imgs:
                    overlays = query_visual_overlays(self.pool, page_id, parsed.get("nodes"))
                    for mime, b64 in raw_imgs:
                        raw_bytes = base64.b64decode(b64)
                        m_mime, m_b64, raw_bytes = mask_screenshot_iframes(raw_bytes, overlays["iframes"])
                        if m_mime:
                            mime, b64 = m_mime, m_b64
                        if overlays["boxes"]:
                            mime, b64, _ = render_offscreen_som(raw_bytes, overlays["boxes"])
                        images.append((mime, b64))

            obs_content = [
                {
                    "type": "text",
                    "text": (
                        f"GOAL: {goal}\nSTEP: {step + 1}/{self.budget.max_steps}\n"
                        f"URL: {cur_url}\nSNAPSHOT:\n{masked_snap}\n"
                        f"CONSOLE:\n{console_txt or 'none'}\nNETWORK:\n{net_txt or 'none'}\n"
                        f"HISTORY:\n" + ("\n".join(self.history[-6:]) or "none")
                    ),
                }
            ]
            for mime, b64 in images:
                obs_content.append({"type": "image", "media_type": mime, "data": b64})
            self.messages.append({"role": "user", "content": obs_content})
            evict_old_images(self.messages, keep=2)

            if self.hud:
                self.hud.thinking(page_id)
            self.model_calls += 1
            try:
                decision = self.vlm_caller(self.messages, self.model_name)
            except QuotaExhaustedError as exc:
                return self._halt_quota(page_id, str(exc))
            except Exception as exc:
                if self._is_quota_error(exc):
                    return self._halt_quota(page_id, str(exc))
                raise

            if self.stop_event.is_set():
                return self._stopped_result(page_id)

            act = str(decision.get("action") or "").strip()
            self.history.append(f"step {step + 1}: {act} {decision.get('reason', '')}".strip())

            if act == "pause_for_auth":
                if self.hud:
                    self.hud.destroy(page_id)
                return {
                    "status": "awaiting_user_signin",
                    "page_id": page_id,
                    "url": cur_url,
                    "message": decision.get("reason") or "Sign in inside the tab, then reply 'Signed in, continue'.",
                }

            if act == "done":
                if not dialog_blocked:
                    shot = self.actions.screenshot(page_id)
                    if self.artifacts:
                        if shot.get("images"):
                            mime, b64 = shot["images"][0]
                            ext = mime.split("/")[-1]
                            self.artifacts.save_bytes(f"final_step_{step + 1}.{ext}", base64.b64decode(b64))
                        elif shot.get("saved_path"):
                            self.artifacts.items.append(shot["saved_path"])
                return self._finish(page_id, decision.get("status", "pass"), decision.get("summary", ""), console_txt, net_txt)

            if self.tool_calls >= self.budget.max_tool_calls:
                return self._finish(page_id, "budget_exceeded", "max_tool_calls exceeded", console_txt, net_txt)

            self.tool_calls += 1
            try:
                last_action_mutated = self._dispatch(page_id, act, decision)
                if act == "navigate":
                    post_nav = True
            except (KeyError, ValueError, TypeError, McpError, PermissionError, RuntimeError) as exc:
                self.history.append(f"ACTION_ERROR ({act}): {exc}")
                last_action_mutated = False

        return self._finish(page_id, "max_steps_exceeded", "step limit reached")

    def _dispatch(self, page_id, act, d):
        if act == "navigate":
            self.actions.navigate(page_id, d["url"], d.get("nav_type", "url"))
            return True
        if act == "click":
            self.actions.click(page_id, d["uid"], d.get("dbl_click", False), reason=d.get("reason", "Clicking"))
            return True
        if act == "click_at":
            self.actions.click_at(page_id, d["x"], d["y"], d.get("width", 1280), d.get("height", 800), reason=d.get("reason", "Clicking"))
            return True
        if act == "hover":
            self.actions.hover(page_id, d["uid"], reason=d.get("reason", "Hovering"))
            return True
        if act == "drag":
            self.actions.drag(page_id, d["from_uid"], d["to_uid"], reason=d.get("reason", "Dragging"))
            return True
        if act == "fill":
            self.actions.fill(page_id, d["uid"], d["value"], reason=d.get("reason", "Typing"))
            return True
        if act == "fill_form":
            self.actions.fill_form(page_id, d["elements"], reason=d.get("reason", "Filling form"))
            return True
        if act == "type_text":
            self.actions.type_text(page_id, d["text"], d.get("submit_key", ""))
            return True
        if act == "press_key":
            self.actions.press_key(page_id, d["key"])
            return True
        if act == "scroll":
            self.actions.scroll(page_id, d.get("dy", 480), d.get("dx", 0))
            return False
        if act == "handle_dialog":
            self.actions.handle_dialog(page_id, d.get("dialog_action", "accept"), d.get("prompt_text", ""))
            return True
        if act == "upload_file":
            self.actions.upload_file(page_id, d["uid"], d["file_paths"])
            return True
        if act == "wait_for":
            self.actions.wait_for(page_id, d["text"], d.get("visible", True), d.get("timeout", 10000))
            return False
        if act == "emulate":
            self.actions.emulate(
                page_id,
                width=d.get("width"),
                height=d.get("height"),
                network=d.get("network"),
                cpu=d.get("cpu"),
                color_scheme=d.get("color_scheme"),
                headers=d.get("headers"),
            )
            return True
        if act == "lighthouse":
            self.actions.lighthouse(page_id, d.get("mode", "navigation"))
            return False
        if act == "perf_start":
            self.actions.perf_start(page_id, d.get("reload", True), d.get("auto_stop", False))
            return False
        if act == "perf_stop":
            self.actions.perf_stop(page_id, d.get("file_path", ""))
            return False
        raise ValueError(f"unknown browser action: {act}")

    def _halt_quota(self, page_id, err):
        if self.hud:
            self.hud.destroy(page_id)
        return {
            "status": "quota_exhausted",
            "model": self.model_name,
            "page_id": page_id,
            "message": f"Model {self.model_name} unavailable/quota exhausted ({err}). Choose how to proceed; no silent model switch performed.",
        }

    def _finish(self, page_id, status, summary, console_txt="", net_txt=""):
        if self.hud:
            self.hud.destroy(page_id)
        return {
            "status": status,
            "summary": summary,
            "page_id": page_id,
            "console_errors": console_txt,
            "network_failures": net_txt,
            "history": list(self.history),
            "artifacts": list(self.artifacts.items) if self.artifacts else [],
        }
