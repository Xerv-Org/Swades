import json
import os
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path

from plugins.browser_mcp.actions import ArtifactStore, BrowserActions
from plugins.browser_mcp.cdp import CdpSidecar, pick_free_port
from plugins.browser_mcp.client import McpClient, McpError, TabPool, build_mcp_command
from plugins.browser_mcp.cocontrol import AuthSessionStore, SigintTakeover, TerminalCoControl
from plugins.browser_mcp.cursor import CursorHUD
from plugins.browser_mcp.loop import BrowserSubagent, BudgetConfig, QuotaExhaustedError
from plugins.browser_mcp.policy import Policy
from plugins.browser_mcp.vision import mask_snapshot

VERSION = "1.0"

PROMPT = (
    "Browser MCP tools drive Chromium via chrome-devtools-mcp with pageId tab isolation, "
    "snapshot-first uid=gen_idx targeting, off-screen vision escalation, live AI cursor HUD, "
    "and policy-gated navigation/uploads/downloads. Use browser_run for autonomous multi-step flows, "
    "browser_resume after user sign-in, or browser_tab/browser_act/browser_inspect for direct control."
)
CHECK = "Browser: verify page state with browser_inspect(kind='snapshot') or screenshot and check console errors."


def _parse_rules(raw):
    out = {}
    for item in str(raw or "").split(","):
        item = item.strip()
        if not item:
            continue
        if "=" in item:
            k, v = item.split("=", 1)
            out[k.strip()] = v.strip().lower()
        else:
            out[item] = "allow"
    return out


def _default_vlm(api):
    model = api.get("AGENT_BROWSER_MODEL") or getattr(api.cfg, "model", "") or "gemini-2.5-flash"
    base_url = (api.get("AGENT_BASE_URL") or getattr(api.cfg, "base_url", "")).rstrip("/")
    key = api.get("AGENT_API_KEY") or getattr(api.cfg, "key", "") or ""
    if not base_url or not key:
        return model, None

    ua = getattr(api.cfg, "ua", "swades/1.0") or "swades/1.0"

    def _post(oai_msgs, use_model):
        body = json.dumps({
            "model": use_model or model,
            "messages": oai_msgs,
            "max_tokens": 1024,
            "response_format": {"type": "json_object"},
        }).encode("utf-8")
        for attempt in range(3):
            req = urllib.request.Request(
                f"{base_url}/chat/completions",
                data=body,
                headers={"Authorization": f"Bearer {key}", "Content-Type": "application/json", "User-Agent": ua},
                method="POST",
            )
            try:
                with urllib.request.urlopen(req, timeout=60) as resp:
                    return json.loads(resp.read().decode("utf-8", "replace"))
            except urllib.error.HTTPError as exc:
                if exc.code == 429 and attempt < 2:
                    wait = min(6.0, float(exc.headers.get("Retry-After") or (2 * (attempt + 1))))
                    time.sleep(wait)
                    continue
                raise

    def call_vlm(messages, use_model):
        sys_msg = (
            "You are a browser subagent. Use exact uid values (e.g. '1_2') from SNAPSHOT. "
            "Respond ONLY with one JSON object matching one of these shapes:\n"
            '- {"action":"navigate","url":"http://..."}\n'
            '- {"action":"click","uid":"1_2","reason":"..."}\n'
            '- {"action":"fill","uid":"1_1","value":"text","reason":"..."}\n'
            '- {"action":"fill_form","elements":[{"uid":"1_1","value":"text"}]}\n'
            '- {"action":"press_key","key":"Enter"}\n'
            '- {"action":"scroll","dy":480}\n'
            '- {"action":"handle_dialog","dialog_action":"accept"}\n'
            '- {"action":"pause_for_auth","reason":"..."}\n'
            '- {"action":"done","status":"pass","summary":"..."}'
        )
        oai_msgs = [{"role": "system", "content": sys_msg}]
        has_images = False
        for m in messages[-6:]:
            parts = []
            for b in m.get("content") or []:
                if isinstance(b, dict) and b.get("type") == "text":
                    parts.append({"type": "text", "text": b["text"]})
                elif isinstance(b, dict) and b.get("type") == "image":
                    has_images = True
                    parts.append({"type": "image_url", "image_url": {"url": f"data:{b['media_type']};base64,{b['data']}"}})
            oai_msgs.append({"role": m.get("role", "user"), "content": parts})
        try:
            data = _post(oai_msgs, use_model)
        except urllib.error.HTTPError as exc:
            detail = exc.read().decode("utf-8", "replace")[:300]
            if exc.code == 400 and has_images:
                text_only = [
                    {"role": m["role"], "content": [p for p in m["content"] if isinstance(p, dict) and p.get("type") == "text"] if isinstance(m["content"], list) else m["content"]}
                    for m in oai_msgs
                ]
                try:
                    data = _post(text_only, use_model)
                except urllib.error.HTTPError as exc2:
                    if exc2.code in (401, 403, 429):
                        raise QuotaExhaustedError(f"HTTP {exc2.code}")
                    raise RuntimeError(f"HTTP {exc2.code}: {exc2.read().decode('utf-8', 'replace')[:200]}")
            elif exc.code in (401, 403, 429):
                raise QuotaExhaustedError(f"HTTP {exc.code}: {detail}")
            else:
                raise RuntimeError(f"HTTP {exc.code}: {detail}")
        raw = data["choices"][0]["message"]["content"]
        return json.loads(raw)

    return model, call_vlm


def setup(api):
    home = Path(getattr(api.cfg, "home", api.data))
    session_id = getattr(api.cfg, "session", "default")
    staged_raw = [s.strip() for s in (api.get("WEB_STAGED") or "").split(",") if s.strip()]
    policy = Policy(
        preset=(api.get("WEB_PRESET") or "auto").lower(),
        execute_rules=_parse_rules(api.get("WEB_ALLOW") or ""),
        download_rules=_parse_rules(api.get("WEB_DOWNLOAD_ALLOW") or ""),
        staged_files=[Path(s) for s in staged_raw],
        allow_private_lan=api.flag("WEB_PRIVATE", "0"),
    )
    for d in [s.strip() for s in (api.get("WEB_DENY") or "").split(",") if s.strip()]:
        policy.grant("deny", d, kind="execute")

    cocontrol = TerminalCoControl(policy)
    auth_store = AuthSessionStore()
    artifacts = ArtifactStore(home, session=session_id)
    state = {"client": None, "pool": None, "hud": None, "actions": None, "cdp": None}
    lock = threading.Lock()
    stop_event = threading.Event()

    def ensure():
        with lock:
            if state["client"] is not None:
                return state["pool"], state["hud"], state["actions"]
            profile_dir = home / "browser_profile"
            dl_dir = home / "downloads"
            dl_dir.mkdir(parents=True, exist_ok=True)
            debug_port = 0 if (api.get("CHROME_DEVTOOLS_MCP_CMD") or api.get("WEB_CDP") or api.flag("WEB_AUTO_CONNECT", "0")) else pick_free_port()
            cmd = build_mcp_command(api.get, profile_dir, debug_port=debug_port)
            timeout = api.num("WEB_TIMEOUT", 45.0)
            client = McpClient(cmd, env=api.env(("DISPLAY", "XAUTHORITY", "WAYLAND_DISPLAY")), timeout=timeout)
            client.initialize()
            pool = TabPool(client)
            hud = CursorHUD(pool, enabled=api.flag("WEB_CURSOR", "1"))
            actions = BrowserActions(pool, policy, hud=hud, artifacts=artifacts, approval_cb=cocontrol.approve)
            cdp = None
            if debug_port:
                try:
                    pool.list_pages()
                except Exception:
                    pass
                cdp = CdpSidecar(debug_port, policy=policy, download_dir=dl_dir, approval_cb=cocontrol.approve)
                cdp.attach()
            state.update({"client": client, "pool": pool, "hud": hud, "actions": actions, "cdp": cdp})
            return pool, hud, actions

    def close():
        with lock:
            if state["cdp"] is not None:
                state["cdp"].close()
            if state["client"] is not None:
                state["client"].close()
            state.update({"client": None, "pool": None, "hud": None, "actions": None, "cdp": None})

    def _pid(a, pool):
        pid = int(a.get("page_id") or 0)
        if pid:
            return pid
        if pool.selected_page_id:
            return pool.selected_page_id
        pages = pool.list_pages()
        if pages:
            pool.selected_page_id = pages[0]["id"]
            return pages[0]["id"]
        new_pid, _ = pool.new_page("about:blank", background=True)
        return new_pid

    def browser_tab(a):
        pool, _, _ = ensure()
        act = str(a.get("action") or "list").lower()
        try:
            if act == "list":
                return json.dumps(pool.list_pages())
            if act == "new":
                pid, _ = pool.new_page(a.get("url") or "about:blank", background=bool(a.get("background", True)))
                return json.dumps({"page_id": pid})
            if act == "select":
                res = pool.select_page(int(a["page_id"]), bring_to_front=bool(a.get("bring_to_front", False)))
                return res["text"] or f"selected {a['page_id']}"
            if act == "close":
                res = pool.close_page(int(a["page_id"]))
                return res["text"] or f"closed {a['page_id']}"
            raise api.ToolError(f"unknown tab action: {act}")
        except (McpError, KeyError, ValueError) as exc:
            raise api.ToolError(str(exc))

    def browser_act(a):
        pool, _, actions = ensure()
        pid = _pid(a, pool)
        act = str(a["action"]).lower()
        try:
            if act == "navigate":
                return actions.navigate(pid, a.get("url") or "", a.get("nav_type") or "url")["text"]
            if act == "click":
                return actions.click(pid, a["uid"], bool(a.get("dbl_click")), reason=a.get("reason") or "Clicking")["text"]
            if act == "click_at":
                return actions.click_at(pid, a["x"], a["y"], a.get("width") or 1280, a.get("height") or 800)["text"]
            if act == "hover":
                return actions.hover(pid, a["uid"])["text"]
            if act == "drag":
                return actions.drag(pid, a["from_uid"], a["to_uid"])["text"]
            if act == "fill":
                return actions.fill(pid, a["uid"], a["value"])["text"]
            if act == "fill_form":
                elems = json.loads(a["elements"]) if isinstance(a["elements"], str) else a["elements"]
                return actions.fill_form(pid, elems)["text"]
            if act == "type_text":
                return actions.type_text(pid, a["text"], a.get("submit_key") or "")["text"]
            if act == "press_key":
                return actions.press_key(pid, a["key"])["text"]
            if act == "scroll":
                return actions.scroll(pid, int(a.get("dy") or 480), int(a.get("dx") or 0))["text"]
            if act == "handle_dialog":
                return actions.handle_dialog(pid, a.get("dialog_action") or "accept", a.get("prompt_text") or "")["text"]
            if act == "upload_file":
                fps = json.loads(a["file_paths"]) if isinstance(a["file_paths"], str) else a["file_paths"]
                return actions.upload_file(pid, a["uid"], fps)["text"]
            if act == "wait_for":
                return actions.wait_for(pid, a["text"], bool(a.get("visible", True)))["text"]
            raise api.ToolError(f"unknown action: {act}")
        except (McpError, PermissionError, KeyError, ValueError, RuntimeError) as exc:
            raise api.ToolError(str(exc))

    def browser_inspect(a):
        pool, _, actions = ensure()
        pid = _pid(a, pool)
        kind = str(a.get("kind") or "snapshot").lower()
        try:
            if kind == "snapshot":
                res = actions.snapshot(pid, selector=a.get("selector") or "", verbose=bool(a.get("verbose")))
                return mask_snapshot(res["text"])
            if kind == "screenshot":
                shot = actions.screenshot(pid, uid=a.get("uid") or "", full_page=bool(a.get("full_page")), file_path=a.get("file_path") or "")
                if shot["images"]:
                    mime, b64 = shot["images"][0]
                    return api.Img(mime, b64, "browser screenshot")
                return shot["saved_path"] or shot["text"] or "screenshot saved"
            if kind == "console":
                return actions.console_messages(pid) or "none"
            if kind == "network":
                return actions.network_requests(pid) or "none"
            if kind == "emulate":
                return actions.emulate(
                    pid,
                    width=a.get("width"),
                    height=a.get("height"),
                    network=a.get("network"),
                    cpu=a.get("cpu"),
                    color_scheme=a.get("color_scheme"),
                )
            if kind == "perf_start":
                return actions.perf_start(pid)["text"]
            if kind == "perf_stop":
                return actions.perf_stop(pid, a.get("file_path") or "")["text"]
            if kind == "perf_insight":
                return actions.perf_insight(pid, a["insight_set_id"], a["insight_name"])["text"]
            if kind == "lighthouse":
                return actions.lighthouse(pid, a.get("mode") or "navigation")["text"]
            if kind == "3p":
                return actions.third_party_tools(pid, a.get("tool_name") or "")["text"]
            if kind == "webauthn":
                cfg = json.loads(a["value"]) if isinstance(a.get("value"), str) else (a.get("value") or {})
                return actions.webauthn(pid, cfg)["text"]
            raise api.ToolError(f"unknown inspect kind: {kind}")
        except (McpError, KeyError, ValueError) as exc:
            raise api.ToolError(str(exc))

    def browser_profile(a):
        act = str(a.get("action") or "status").lower()
        if act == "status":
            return json.dumps({
                "preset": policy.preset,
                "execute_rules": policy.execute_rules,
                "download_rules": policy.download_rules,
                "paused_auth": auth_store.get(session_id),
                "artifacts": artifacts.items,
            })
        if act == "preset":
            val = str(a.get("value") or "").lower()
            if val not in ("review", "auto", "turbo"):
                raise api.ToolError("preset must be review, auto, or turbo")
            policy.preset = val
            return f"preset={val}"
        if act in ("allow", "deny"):
            policy.grant(a.get("scope") or "conv", str(a["value"]), kind=a.get("kind") or "execute")
            return f"{act} {a['value']}"
        if act == "clear_task":
            policy.clear_task_grants()
            return "cleared"
        raise api.ToolError(f"unknown profile action: {act}")

    def browser_run(a):
        pool, hud, actions = ensure()
        model, vlm = _default_vlm(api)
        if a.get("model"):
            model = str(a["model"])
        if vlm is None:
            raise api.ToolError("browser_run requires configured API key and base_url")
        stop_event.clear()
        agent = BrowserSubagent(
            pool,
            actions,
            hud=hud,
            artifacts=artifacts,
            vlm_caller=vlm,
            stop_event=stop_event,
            budget=BudgetConfig(max_steps=int(a.get("max_steps") or 16)),
            model_name=model,
        )
        with SigintTakeover(stop_event):
            res = agent.run(str(a["task"]), start_url=a.get("url") or "", page_id=a.get("page_id"))
        if res.get("status") == "awaiting_user_signin":
            auth_store.pause(session_id, res["page_id"], res.get("url", ""), str(a["task"]), res.get("message", ""))
        return json.dumps(res, ensure_ascii=False)

    def browser_resume(a):
        paused = auth_store.pop(session_id)
        if not paused:
            raise api.ToolError("no paused sign-in session to resume")
        return browser_run({"task": a.get("instruction") or paused["goal"], "page_id": paused["page_id"]})

    need, opt = api.need, api.opt
    api.tool("browser_run", "Run isolated 9-stage browser subagent on a task and optional URL.", {"task": need(), "url": opt(), "model": opt(), "max_steps": opt("integer"), "page_id": opt("integer")}, browser_run)
    api.tool("browser_resume", "Resume a paused sign-in browser tab on its preserved pageId.", {"instruction": opt()}, browser_resume)
    api.tool("browser_tab", "Manage pageId tabs: list, new, select, close.", {"action": opt(), "url": opt(), "page_id": opt("integer"), "background": opt("boolean"), "bring_to_front": opt("boolean")}, browser_tab)
    api.tool("browser_act", "Execute structured browser action on page_id (navigate, click, click_at, hover, drag, fill, fill_form, type_text, press_key, scroll, handle_dialog, upload_file, wait_for).", {"action": need(), "page_id": opt("integer"), "uid": opt(), "value": opt(), "url": opt(), "nav_type": opt(), "elements": opt(), "x": opt("number"), "y": opt("number"), "width": opt("integer"), "height": opt("integer"), "from_uid": opt(), "to_uid": opt(), "key": opt(), "text": opt(), "submit_key": opt(), "dy": opt("integer"), "dx": opt("integer"), "dbl_click": opt("boolean"), "dialog_action": opt(), "prompt_text": opt(), "file_paths": opt(), "visible": opt("boolean"), "reason": opt()}, browser_act)
    api.tool("browser_inspect", "Inspect or profile page_id: snapshot, screenshot, console, network, emulate, perf_start, perf_stop, perf_insight, lighthouse, 3p, webauthn.", {"kind": opt(), "page_id": opt("integer"), "selector": opt(), "verbose": opt("boolean"), "uid": opt(), "full_page": opt("boolean"), "file_path": opt(), "width": opt("integer"), "height": opt("integer"), "network": opt(), "cpu": opt("integer"), "color_scheme": opt(), "insight_set_id": opt(), "insight_name": opt(), "mode": opt(), "tool_name": opt(), "value": opt()}, browser_inspect, safe=True)
    api.tool("browser_profile", "Inspect or update browser policy preset, allow/deny rules, and auth status.", {"action": opt(), "value": opt(), "scope": opt(), "kind": opt()}, browser_profile, safe=True)
    api.prompt(PROMPT)
    api.check(CHECK)
    api.on_exit(close)
