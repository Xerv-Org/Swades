import json
import os
import re
import shutil
import time
import urllib.parse

from engine.auth import AuthError, authenticate_headers
from engine.git_ops import GitError, bootstrap_repo, get_diff, sync_repo
from engine.handoff_api import HandoffAPI
from engine.profiles import discover_installed_plugins
from engine.routines import MAX_WEBHOOK_BYTES, RoutineError
from engine.runner import RunnerError
from engine.workspaces import WorkspaceError

MAX_BODY_BYTES = 1024 * 1024


class EngineAPI:
    def __init__(self, workspaces, runner, routines=None):
        self.workspaces = workspaces
        self.runner = runner
        self.routines = routines
        self.handoffs = HandoffAPI(workspaces, runner)

    def _cors_headers(self, handler):
        origins = [x.strip() for x in os.environ.get("SWADES_CORS_ORIGINS", "").split(",") if x.strip()]
        if not origins:
            return
        req_origin = handler.headers.get("Origin", "")
        if "*" in origins:
            handler.send_header("Access-Control-Allow-Origin", "*")
        elif req_origin in origins:
            handler.send_header("Access-Control-Allow-Origin", req_origin)
        handler.send_header("Access-Control-Allow-Headers", "Authorization, Content-Type, Last-Event-ID, X-Swades-Signature")
        handler.send_header("Access-Control-Allow-Methods", "GET, POST, PATCH, DELETE, OPTIONS")

    def _json(self, handler, status, payload):
        body = json.dumps(payload, ensure_ascii=False, default=str).encode("utf-8")
        handler.send_response(status)
        handler.send_header("Content-Type", "application/json")
        self._cors_headers(handler)
        handler.end_headers()
        handler.wfile.write(body)

    def _err(self, handler, status, code, message, details=None):
        self._json(handler, status, {"error": {"code": code, "message": message, "details": details or {}}})

    def _read_json(self, handler):
        n = int(handler.headers.get("Content-Length") or 0)
        if n > MAX_BODY_BYTES:
            raise RunnerError("payload_too_large", "request body exceeds 1 MB", 413)
        raw = handler.rfile.read(n) if n > 0 else b"{}"
        try:
            d = json.loads(raw or b"{}")
        except ValueError:
            raise RunnerError("invalid_json", "invalid json body", 400)
        if not isinstance(d, dict):
            raise RunnerError("invalid_json", "json body must be an object", 400)
        return d

    def handle(self, handler, method, raw_path):
        parsed = urllib.parse.urlsplit(raw_path)
        path = parsed.path
        if not path.startswith("/v1/"):
            return False
        if self.handoffs.handle(handler, method, raw_path):
            return True

        if method == "OPTIONS":
            handler.send_response(204)
            self._cors_headers(handler)
            handler.end_headers()
            return True

        if method == "GET" and path == "/v1/health":
            total_r, active_r = self.routines.counts() if self.routines else (0, 0)
            self._json(handler, 200, {
                "ok": True,
                "uptime_sec": round(time.time() - self.runner.started_at, 2),
                "active_runs": self.runner.active_runs_count(),
                "bwrap_available": shutil.which("bwrap") is not None,
                "installed_plugins": discover_installed_plugins(self.runner.plugin_dir),
                "routines_enabled": self.routines is not None,
                "active_routines": active_r,
                "total_routines": total_r,
            })
            return True

        m_wh = re.fullmatch(r"/v1/webhooks/([^/]+)/([^/]+)", path)
        if method == "POST" and m_wh:
            if not self.routines:
                self._err(handler, 404, "not_found", "routines disabled")
                return True
            try:
                n = int(handler.headers.get("Content-Length") or 0)
                if n > MAX_WEBHOOK_BYTES:
                    self._err(handler, 413, "payload_too_large", "webhook body exceeds 256 KB")
                    return True
                raw = handler.rfile.read(n) if n > 0 else b""
                sig = handler.headers.get("X-Swades-Signature") or handler.headers.get("x-swades-signature") or ""
                res = self.routines.verify_and_trigger_webhook(
                    urllib.parse.unquote(m_wh.group(1)),
                    urllib.parse.unquote(m_wh.group(2)),
                    sig,
                    raw,
                )
                self._json(handler, 200 if res.get("skipped") else 202, res)
            except (RoutineError, WorkspaceError, RunnerError) as exc:
                self._err(handler, exc.status, exc.code, exc.message, getattr(exc, "details", None))
            return True

        try:
            owner_id = self.handoffs.auth.authenticate_headers(handler.headers)["user_id"]
            qs = urllib.parse.parse_qs(parsed.query)

            if method == "POST" and path == "/v1/workspaces":
                d = self._read_json(handler)
                ws = self.workspaces.create_workspace(
                    owner_id,
                    name=d.get("name", ""),
                    workspace_id=d.get("id"),
                    default_profile=d.get("default_profile", "auto"),
                    repo_url=d.get("repo_url", ""),
                    init_git=bool(d.get("init_git", False)),
                    budget_usd=d.get("budget_usd"),
                )
                if d.get("repo_url") or d.get("init_git"):
                    try:
                        has_git, base = bootstrap_repo(ws["root"], repo_url=d.get("repo_url", ""), init_git=bool(d.get("init_git", False)))
                        ws = self.workspaces.update_workspace(owner_id, ws["id"], has_git=has_git, base_branch=base, active_branch=base)
                    except Exception:
                        self.workspaces.delete_workspace(owner_id, ws["id"])
                        raise
                self._json(handler, 201, ws)
                return True

            if method == "GET" and path == "/v1/workspaces":
                self._json(handler, 200, {"workspaces": self.workspaces.list_workspaces(owner_id)})
                return True

            m_ws = re.fullmatch(r"/v1/workspaces/([^/]+)", path)
            if m_ws:
                wid = urllib.parse.unquote(m_ws.group(1))
                if method == "GET":
                    ws = self.workspaces.get_workspace(owner_id, wid)
                    ws["plan"] = self.runner.get_plan(owner_id, wid)
                    self._json(handler, 200, ws)
                    return True
                if method == "DELETE":
                    self._json(handler, 200, self.workspaces.delete_workspace(owner_id, wid))
                    return True

            m_act = re.fullmatch(r"/v1/workspaces/([^/]+)/(plan|status|audit|checkpoints|undo|diff|git/sync|kill|resume|runs|artifacts(?:/(?:raw|archive))?)", path)
            if m_act:
                wid, act = urllib.parse.unquote(m_act.group(1)), m_act.group(2)
                if method == "GET" and act == "plan":
                    self._json(handler, 200, {"plan": self.runner.get_plan(owner_id, wid)})
                    return True
                if method == "DELETE" and act == "plan":
                    self._json(handler, 200, self.runner.clear_plan(owner_id, wid))
                    return True
                if method == "GET" and act == "artifacts":
                    self._json(handler, 200, {"artifacts": self.runner.list_artifacts(owner_id, wid)})
                    return True
                if method == "GET" and act == "artifacts/archive":
                    raw_zip, safe_wid = self.runner.build_artifact_archive(owner_id, wid)
                    handler.send_response(200)
                    handler.send_header("Content-Type", "application/zip")
                    handler.send_header("X-Content-Type-Options", "nosniff")
                    handler.send_header("Content-Disposition", f'attachment; filename="{safe_wid}.zip"')
                    self._cors_headers(handler)
                    handler.end_headers()
                    handler.wfile.write(raw_zip)
                    return True
                if method == "GET" and act == "artifacts/raw":
                    rel = (qs.get("path") or [""])[0]
                    dl = (qs.get("download") or ["0"])[0] == "1"
                    raw, mime, fname = self.runner.read_artifact_raw(owner_id, wid, rel)
                    handler.send_response(200)
                    handler.send_header("Content-Type", mime)
                    handler.send_header("X-Content-Type-Options", "nosniff")
                    if dl:
                        safe_fn = re.sub(r'[^A-Za-z0-9._-]', "_", fname)
                        handler.send_header("Content-Disposition", f'attachment; filename="{safe_fn}"')
                    self._cors_headers(handler)
                    handler.end_headers()
                    handler.wfile.write(raw)
                    return True
                if method == "GET" and act == "status":
                    self._json(handler, 200, self.runner.admin_cmd(owner_id, wid, "--status"))
                    return True
                if method == "GET" and act == "audit":
                    lim = min(500, max(1, int((qs.get("limit") or ["100"])[0])))
                    off = max(0, int((qs.get("offset") or ["0"])[0]))
                    self._json(handler, 200, self.runner.read_audit(owner_id, wid, limit=lim, offset=off))
                    return True
                if method == "GET" and act == "checkpoints":
                    self._json(handler, 200, self.runner.admin_cmd(owner_id, wid, "--checkpoints"))
                    return True
                if method == "POST" and act == "undo":
                    d = self._read_json(handler)
                    cid = str(d.get("checkpoint_id") or "")
                    self._json(handler, 200, self.runner.admin_cmd(owner_id, wid, "--undo", cid, locked=True))
                    return True
                if method == "GET" and act == "diff":
                    ws = self.workspaces.get_workspace(owner_id, wid)
                    self._json(handler, 200, get_diff(ws["root"], ws.get("has_git", False)))
                    return True
                if method == "POST" and act == "git/sync":
                    d = self._read_json(handler)
                    with self.workspaces.acquire_lock(owner_id, wid) as ws:
                        res = sync_repo(ws["root"], ws.get("has_git", False), d.get("action"), branch=d.get("branch", ""), message=d.get("message", ""))
                    self._json(handler, 200, res)
                    return True
                if method == "POST" and act == "kill":
                    ws = self.workspaces.get_workspace(owner_id, wid)
                    if ws.get("active_run_id"):
                        self.runner.cancel_run(owner_id, ws["active_run_id"])
                    self._json(handler, 200, self.runner.admin_cmd(owner_id, wid, "--stop"))
                    return True
                if method == "POST" and act == "resume":
                    self._json(handler, 200, self.runner.admin_cmd(owner_id, wid, "--resume"))
                    return True
                if method == "GET" and act == "runs":
                    lim = min(200, max(1, int((qs.get("limit") or ["50"])[0])))
                    self._json(handler, 200, {"runs": self.runner.list_runs(owner_id, wid, limit=lim)})
                    return True
                if method == "POST" and act == "runs":
                    d = self._read_json(handler)
                    run = self.runner.start_run(
                        owner_id,
                        wid,
                        prompt=d.get("prompt", ""),
                        mode=d.get("mode", "auto"),
                        profile=d.get("profile", "auto"),
                        plugins=d.get("plugins"),
                        continue_session=d.get("continue_session", ""),
                        isolate_branch=bool(d.get("isolate_branch", True)),
                        branch=d.get("branch", ""),
                    )
                    self._json(handler, 202, run)
                    return True

            m_run = re.fullmatch(r"/v1/runs/([^/]+)(?:/(events|approve|reject|cancel))?", path)
            if m_run:
                rid, r_act = urllib.parse.unquote(m_run.group(1)), m_run.group(2)
                if method == "GET" and not r_act:
                    self._json(handler, 200, self.runner.get_run(owner_id, rid))
                    return True
                if method == "GET" and r_act == "events":
                    raw_since = handler.headers.get("Last-Event-ID") or (qs.get("since") or ["0"])[0]
                    try:
                        since_id = max(0, int(raw_since))
                    except (TypeError, ValueError):
                        since_id = 0
                    if (qs.get("once") or [""])[0] in ("1", "true"):
                        self._json(handler, 200, self.runner.get_run_events(owner_id, rid, since_id))
                        return True
                    self.runner.get_run(owner_id, rid)
                    handler.send_response(200)
                    handler.send_header("Content-Type", "text/event-stream")
                    handler.send_header("Cache-Control", "no-cache, no-transform")
                    handler.send_header("X-Accel-Buffering", "no")
                    handler.send_header("Connection", "close")
                    self._cors_headers(handler)
                    handler.end_headers()
                    handler.close_connection = True
                    try:
                        import socket as _sock
                        handler.connection.setsockopt(_sock.IPPROTO_TCP, _sock.TCP_NODELAY, 1)
                    except Exception:
                        pass
                    try:
                        handler.wfile.write(b": connected\n\n")
                        handler.wfile.flush()
                        self.runner.stream_events(owner_id, rid, since_id, handler.wfile)
                    except (BrokenPipeError, ConnectionResetError):
                        pass
                    return True
                if method == "POST" and r_act == "approve":
                    self._json(handler, 202, self.runner.approve_run(owner_id, rid))
                    return True
                if method == "POST" and r_act == "reject":
                    self._json(handler, 200, self.runner.reject_run(owner_id, rid))
                    return True
                if method == "POST" and r_act == "cancel":
                    self._json(handler, 200, self.runner.cancel_run(owner_id, rid))
                    return True

            m_ws_ag = re.fullmatch(r"/v1/workspaces/([^/]+)/agents(?:/([^/]+)(?:/(message|stop))?)?", path)
            if m_ws_ag:
                wid = urllib.parse.unquote(m_ws_ag.group(1))
                aid = urllib.parse.unquote(m_ws_ag.group(2)) if m_ws_ag.group(2) else None
                ag_act = m_ws_ag.group(3)
                if method == "GET" and not aid:
                    self._json(handler, 200, {"agents": self.runner.list_agents(owner_id, wid)})
                    return True
                if method == "GET" and aid and not ag_act:
                    self._json(handler, 200, self.runner.get_agent(owner_id, wid, aid))
                    return True
                if method == "POST" and aid and ag_act == "message":
                    d = self._read_json(handler)
                    self._json(handler, 200, self.runner.message_agent(owner_id, wid, aid, d.get("message", ""), mode=d.get("mode", "steer")))
                    return True
                if method == "POST" and aid and ag_act == "stop":
                    self._json(handler, 200, self.runner.stop_agent(owner_id, wid, aid))
                    return True

            m_ws_rt = re.fullmatch(r"/v1/workspaces/([^/]+)/routines", path)
            if m_ws_rt and self.routines:
                wid = urllib.parse.unquote(m_ws_rt.group(1))
                if method == "POST":
                    self._json(handler, 201, self.routines.create(owner_id, wid, self._read_json(handler)))
                    return True
                if method == "GET":
                    self._json(handler, 200, {"routines": self.routines.list_for_workspace(owner_id, wid)})
                    return True

            m_rt = re.fullmatch(r"/v1/routines/([^/]+)(?:/(trigger))?", path)
            if m_rt and self.routines:
                rt_id, r_act = urllib.parse.unquote(m_rt.group(1)), m_rt.group(2)
                if method == "GET" and not r_act:
                    self._json(handler, 200, self.routines.get(owner_id, rt_id))
                    return True
                if method == "PATCH" and not r_act:
                    self._json(handler, 200, self.routines.update(owner_id, rt_id, self._read_json(handler)))
                    return True
                if method == "DELETE" and not r_act:
                    self._json(handler, 200, self.routines.delete(owner_id, rt_id))
                    return True
                if method == "POST" and r_act == "trigger":
                    res = self.routines.trigger(owner_id, rt_id)
                    self._json(handler, 200 if res.get("skipped") else 202, res)
                    return True

            self._err(handler, 404, "not_found", f"unknown endpoint: {path}")
            return True
        except (AuthError, WorkspaceError, GitError, RunnerError, RoutineError) as exc:
            self._err(handler, exc.status, exc.code, exc.message, getattr(exc, "details", None))
            return True
        except ValueError as exc:
            self._err(handler, 400, "bad_request", str(exc))
            return True
