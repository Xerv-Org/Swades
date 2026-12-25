import fcntl
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import threading
import time
import uuid
from pathlib import Path

from engine.git_ops import get_diff, isolate_run_branch
from engine.profiles import discover_installed_plugins, resolve_profile
from engine.workspaces import WorkspaceError, atomic_write_json

SENSITIVE_ENV = frozenset({"SWADES_API_TOKEN", "SWADES_JWT_SECRET"})


class RunnerError(Exception):
    def __init__(self, code, message, status=400, details=None):
        super().__init__(message)
        self.code = code
        self.message = message
        self.status = status
        self.details = details or {}


def validate_cloud_sandbox():
    if os.environ.get("SWADES_CLOUD_MODE") == "1" and os.environ.get("SWADES_ALLOW_UNSANDBOXED") != "1":
        if shutil.which("bwrap") is None:
            raise RuntimeError("SWADES_CLOUD_MODE=1 requires bwrap unless SWADES_ALLOW_UNSANDBOXED=1")


class RunManager:
    def __init__(self, workspaces, hitl=None, main_script=None, plugin_dir=None, started_at=None):
        self.workspaces = workspaces
        self.hitl = hitl
        self.install_dir = workspaces.install_dir
        self.main_script = Path(main_script or (self.install_dir / "main.py")).resolve()
        self.plugin_dir = Path(plugin_dir or (self.install_dir / "plugins")).resolve()
        self.runs_dir = self.workspaces.engine_home / "runs"
        self.runs_dir.mkdir(parents=True, exist_ok=True)
        self.started_at = started_at or time.time()
        self.max_concurrent = max(1, int(os.environ.get("SWADES_MAX_CONCURRENT_RUNS", "4")))
        self._lock = threading.Lock()
        self._procs = {}
        self._conds = {}
        self._run_locks = {}

    def _run_path(self, run_id):
        if not re.fullmatch(r"[a-z0-9_-]{4,64}", str(run_id or "")):
            raise RunnerError("invalid_run_id", "invalid run_id", 400)
        return self.runs_dir / f"{run_id}.json"

    def _events_path(self, ws_home, run_id):
        p = Path(ws_home) / "runs" / f"{run_id}.events.jsonl"
        p.parent.mkdir(parents=True, exist_ok=True)
        return p

    def _cond(self, run_id):
        with self._lock:
            c = self._conds.get(run_id)
            if c is None:
                c = threading.Condition()
                self._conds[run_id] = c
            return c

    def _emit_event(self, run, ev_type, data):
        ep = Path(run["events_path"])
        ep.parent.mkdir(parents=True, exist_ok=True)
        cond = self._cond(run["id"])
        with cond:
            next_id = 1
            if ep.is_file():
                try:
                    lines = [ln for ln in ep.read_text(encoding="utf-8").splitlines() if ln.strip()]
                    if lines:
                        next_id = json.loads(lines[-1]).get("id", len(lines)) + 1
                except Exception:
                    next_id = 1
            ev = {"id": next_id, "ts": time.time(), "type": ev_type, "data": data}
            with open(ep, "a", encoding="utf-8") as f:
                f.write(json.dumps(ev, ensure_ascii=False) + "\n")
                f.flush()
            cond.notify_all()
        return ev

    def emit_hitl_event(self, ev_type, rec):
        user = str((rec or {}).get("user") or "default")
        with self._lock:
            active_ids = list(self._procs.keys())
        for rid in active_ids:
            try:
                r = self._load_run(rid)
                if r.get("owner_id") == user and r.get("status") == "running":
                    self._emit_event(r, ev_type, rec)
            except Exception:
                pass

    def _save_run(self, run):
        atomic_write_json(self._run_path(run["id"]), run)

    def _load_run(self, run_id):
        p = self._run_path(run_id)
        if not p.is_file():
            raise RunnerError("not_found", f"run {run_id} not found", 404)
        return json.loads(p.read_text(encoding="utf-8"))

    def get_run(self, owner_id, run_id):
        r = self._load_run(run_id)
        if r.get("owner_id") != owner_id:
            raise RunnerError("not_found", f"run {run_id} not found", 404)
        return r

    def active_runs_count(self):
        with self._lock:
            return len(self._procs)

    def _acquire_ws_run_lock(self, owner_id, workspace_id):
        ws = self.workspaces.get_workspace(owner_id, workspace_id)
        mem = self.workspaces._mem_lock(owner_id, workspace_id)
        if not mem.acquire(blocking=False):
            cur = self.workspaces.get_workspace(owner_id, workspace_id)
            raise WorkspaceError("workspace_busy", "workspace already has an active run", 409, {"active_run_id": cur.get("active_run_id") or ""})
        lock_file = Path(ws["home"]) / ".workspace.lock"
        lock_file.parent.mkdir(parents=True, exist_ok=True)
        fd = open(lock_file, "a+", encoding="utf-8")
        try:
            fcntl.flock(fd.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            fd.close()
            mem.release()
            cur = self.workspaces.get_workspace(owner_id, workspace_id)
            raise WorkspaceError("workspace_busy", "workspace lock held", 409, {"active_run_id": cur.get("active_run_id") or ""})

        def release():
            try:
                fcntl.flock(fd.fileno(), fcntl.LOCK_UN)
            finally:
                fd.close()
                mem.release()

        return ws, release

    def _build_sub_env(self, ws, prof_info):
        env = {k: v for k, v in os.environ.items() if k not in SENSITIVE_ENV}
        env["AGENT_ROOT"] = ws["root"]
        env["AGENT_HOME"] = ws["home"]
        env["AGENT_PLUGINS"] = ",".join(prof_info["plugins"])
        env["AGENT_PLUGIN_TOOLS"] = str(prof_info["plugin_tools"])
        env["PYTHONUNBUFFERED"] = "1"
        env["PYTHONDONTWRITEBYTECODE"] = "1"
        if ws.get("budget_usd") is not None:
            env["AGENT_BUDGET"] = str(ws["budget_usd"])
        if os.environ.get("SWADES_CLOUD_MODE") == "1" and os.environ.get("SWADES_ALLOW_UNSANDBOXED") != "1":
            env["AGENT_SANDBOX"] = "bwrap"
        return env

    def _spawn_worker(self, run, ws, cli_args, sub_env, release_fn):
        def worker():
            proc = None
            try:
                cmd = [sys.executable, "-u", str(self.main_script), *cli_args]
                proc = subprocess.Popen(
                    cmd,
                    cwd=ws["root"],
                    env=sub_env,
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    text=True,
                    start_new_session=True,
                )
                with self._lock:
                    self._procs[run["id"]] = proc
                stdout_lines = []
                stderr_lines = []

                def drain_err():
                    for line in proc.stderr:
                        ln = line.rstrip("\n")
                        stderr_lines.append(ln)
                        if ln.strip():
                            self._emit_event(run, "log", {"stream": "stderr", "line": ln})

                t_err = threading.Thread(target=drain_err, daemon=True)
                t_err.start()
                for line in proc.stdout:
                    ln = line.rstrip("\n")
                    stdout_lines.append(ln)
                t_err.join(timeout=5)
                rc = proc.wait()

                with self._lock:
                    cancelled = run.get("_cancel_requested", False)
                    self._procs.pop(run["id"], None)

                cur = self._load_run(run["id"])
                if cancelled or cur.get("status") == "cancelled":
                    cur["status"] = "cancelled"
                    cur["exit_code"] = 130
                    cur["finished_at"] = time.time()
                    self._save_run(cur)
                    self.workspaces.update_workspace(run["owner_id"], ws["id"], active_run_id="")
                    return

                parsed = None
                for ln in reversed(stdout_lines):
                    s = ln.strip()
                    if s.startswith("{") and s.endswith("}"):
                        try:
                            parsed = json.loads(s)
                            break
                        except Exception:
                            pass

                cur["exit_code"] = rc
                cur["finished_at"] = time.time()
                if parsed:
                    cur["session_id"] = parsed.get("session") or cur.get("session_id") or ""
                    cur["checkpoint_id"] = parsed.get("checkpoint") or cur.get("checkpoint_id") or ""
                    cur["ledger"] = parsed.get("ledger")
                    cur["result"] = parsed.get("result") or ""
                    st = parsed.get("status") or ("done" if rc == 0 else "error")
                else:
                    cur["result"] = "\n".join(stdout_lines or stderr_lines)[-4000:]
                    st = "done" if rc == 0 else "error"

                cur["diff_summary"] = get_diff(ws["root"], ws.get("has_git", False))
                if run["mode"] == "plan" and rc == 0 and st in ("plan", "done"):
                    cur["status"] = "awaiting_approval"
                elif rc == 0:
                    cur["status"] = "done"
                else:
                    cur["status"] = "error"
                self._save_run(cur)
                ws_updates = {"active_run_id": ""}
                if cur.get("session_id"):
                    ws_updates["last_session_id"] = cur["session_id"]
                if cur.get("checkpoint_id"):
                    ws_updates["last_checkpoint_id"] = cur["checkpoint_id"]
                self.workspaces.update_workspace(run["owner_id"], ws["id"], **ws_updates)
                ev_type = "done" if cur["status"] in ("done", "awaiting_approval") else "error"
                self._emit_event(cur, ev_type, {"status": cur["status"], "exit_code": rc, "session_id": cur.get("session_id", ""), "result": cur.get("result", "")})
            except Exception as exc:
                with self._lock:
                    self._procs.pop(run["id"], None)
                try:
                    cur = self._load_run(run["id"])
                    cur["status"] = "error"
                    cur["exit_code"] = 1
                    cur["result"] = str(exc)
                    cur["finished_at"] = time.time()
                    self._save_run(cur)
                    self._emit_event(cur, "error", {"error": str(exc)})
                except Exception:
                    pass
                self.workspaces.update_workspace(run["owner_id"], ws["id"], active_run_id="")
            finally:
                release_fn()

        threading.Thread(target=worker, daemon=True).start()

    def start_run(self, owner_id, workspace_id, prompt, mode="auto", profile="auto", plugins=None, continue_session="", isolate_branch=True, branch=""):
        if mode not in ("plan", "auto"):
            raise RunnerError("invalid_mode", "mode must be plan or auto", 400)
        if not str(prompt or "").strip():
            raise RunnerError("empty_prompt", "prompt is required", 400)
        with self._lock:
            if len(self._procs) >= self.max_concurrent:
                raise RunnerError("concurrency_limit", "max concurrent runs reached", 429)

        ws, release_fn = self._acquire_ws_run_lock(owner_id, workspace_id)
        try:
            installed = discover_installed_plugins(self.plugin_dir)
            prof_info = resolve_profile(prompt, profile, ws, installed, requested_plugins=plugins)
            run_id = uuid.uuid4().hex[:12]
            active_branch = ws.get("active_branch") or ""
            if ws.get("has_git") and prof_info["profile"] in ("code", "hybrid") and mode == "auto" and isolate_branch:
                active_branch = isolate_run_branch(ws["root"], run_id, branch_name=branch or None)
                ws = self.workspaces.update_workspace(owner_id, workspace_id, active_branch=active_branch)

            cli_args = [f"--{mode}", "--json"]
            if continue_session:
                cli_args += ["--continue", str(continue_session)]
            cli_args.append(str(prompt))

            run = {
                "id": run_id,
                "run_id": run_id,
                "owner_id": owner_id,
                "workspace_id": workspace_id,
                "prompt": str(prompt),
                "mode": mode,
                "requested_profile": profile,
                "resolved_profile": prof_info["profile"],
                "resolved_plugins": prof_info["plugins"],
                "plugin_tools": prof_info["plugin_tools"],
                "branch": active_branch,
                "status": "running",
                "session_id": str(continue_session or ""),
                "checkpoint_id": "",
                "exit_code": None,
                "result": "",
                "ledger": None,
                "diff_summary": None,
                "events_path": str(self._events_path(ws["home"], run_id)),
                "created_at": time.time(),
                "finished_at": None,
            }
            self._save_run(run)
            self.workspaces.update_workspace(owner_id, workspace_id, active_run_id=run_id)
            self._emit_event(run, "started", {
                "run_id": run_id,
                "resolved_profile": run["resolved_profile"],
                "resolved_plugins": run["resolved_plugins"],
                "branch": active_branch,
            })
            sub_env = self._build_sub_env(ws, prof_info)
            self._spawn_worker(run, ws, cli_args, sub_env, release_fn)
            return run
        except Exception:
            release_fn()
            raise

    def approve_run(self, owner_id, run_id):
        run = self.get_run(owner_id, run_id)
        if run.get("status") != "awaiting_approval":
            raise RunnerError("invalid_state", "run is not awaiting approval", 409)
        with self._lock:
            if len(self._procs) >= self.max_concurrent:
                raise RunnerError("concurrency_limit", "max concurrent runs reached", 429)
        ws, release_fn = self._acquire_ws_run_lock(owner_id, run["workspace_id"])
        try:
            prof_info = {"profile": run["resolved_profile"], "plugins": run["resolved_plugins"], "plugin_tools": run.get("plugin_tools", 10)}
            active_branch = ws.get("active_branch") or ""
            if ws.get("has_git") and prof_info["profile"] in ("code", "hybrid"):
                active_branch = isolate_run_branch(ws["root"], run_id)
                ws = self.workspaces.update_workspace(owner_id, ws["id"], active_branch=active_branch)
            run["mode"] = "auto"
            run["status"] = "running"
            run["branch"] = active_branch
            self._save_run(run)
            self.workspaces.update_workspace(owner_id, ws["id"], active_run_id=run_id)
            cli_args = ["--auto", "--json"]
            if run.get("session_id"):
                cli_args += ["--continue", run["session_id"]]
            cli_args.append(run["prompt"])
            self._emit_event(run, "started", {"run_id": run_id, "approved": True, "session_id": run.get("session_id", "")})
            self._spawn_worker(run, ws, cli_args, self._build_sub_env(ws, prof_info), release_fn)
            return run
        except Exception:
            release_fn()
            raise

    def reject_run(self, owner_id, run_id):
        run = self.get_run(owner_id, run_id)
        if run.get("status") != "awaiting_approval":
            raise RunnerError("invalid_state", "run is not awaiting approval", 409)
        run["status"] = "rejected"
        run["finished_at"] = time.time()
        self._save_run(run)
        self._emit_event(run, "done", {"status": "rejected"})
        return run

    def cancel_run(self, owner_id, run_id):
        run = self.get_run(owner_id, run_id)
        with self._lock:
            proc = self._procs.get(run_id)
            run["_cancel_requested"] = True
        if proc is not None and proc.poll() is None:
            try:
                pgid = os.getpgid(proc.pid)
                os.killpg(pgid, signal.SIGTERM)
                deadline = time.time() + 5.0
                while time.time() < deadline and proc.poll() is None:
                    time.sleep(0.05)
                if proc.poll() is None:
                    os.killpg(pgid, signal.SIGKILL)
                proc.wait(timeout=2)
            except ProcessLookupError:
                pass
        with self._lock:
            self._procs.pop(run_id, None)
        run["status"] = "cancelled"
        run["exit_code"] = 130
        run["finished_at"] = time.time()
        self._save_run(run)
        self.workspaces.update_workspace(owner_id, run["workspace_id"], active_run_id="")
        self._emit_event(run, "cancelled", {"status": "cancelled", "exit_code": 130})
        return run

    def stream_events(self, owner_id, run_id, since_id, wfile):
        run = self.get_run(owner_id, run_id)
        ep = Path(run["events_path"])
        last_sent = int(since_id or 0)
        cond = self._cond(run_id)
        terminal = {"done", "error", "cancelled"}
        while True:
            rows = []
            if ep.is_file():
                for ln in ep.read_text(encoding="utf-8").splitlines():
                    if not ln.strip():
                        continue
                    try:
                        ev = json.loads(ln)
                        if int(ev.get("id", 0)) > last_sent:
                            rows.append(ev)
                    except Exception:
                        pass
            for ev in rows:
                msg = f"id: {ev['id']}\nevent: {ev['type']}\ndata: {json.dumps(ev['data'], ensure_ascii=False)}\n\n"
                wfile.write(msg.encode("utf-8"))
                wfile.flush()
                last_sent = int(ev["id"])
                if ev["type"] in terminal:
                    return
            cur = self._load_run(run_id)
            if cur.get("status") in ("done", "error", "cancelled", "rejected", "interrupted", "awaiting_approval") and not rows:
                return
            with cond:
                if not cond.wait(timeout=15.0):
                    wfile.write(b": keepalive\n\n")
                    wfile.flush()

    def admin_cmd(self, owner_id, workspace_id, flag, arg="", locked=False):
        def _exec(ws):
            env = {k: v for k, v in os.environ.items() if k not in SENSITIVE_ENV}
            env["AGENT_ROOT"] = ws["root"]
            env["AGENT_HOME"] = ws["home"]
            cmd = [sys.executable, str(self.main_script), flag]
            if arg:
                cmd.append(str(arg))
            r = subprocess.run(cmd, cwd=ws["root"], env=env, capture_output=True, text=True, timeout=30, stdin=subprocess.DEVNULL)
            if r.returncode != 0:
                raise RunnerError("admin_cmd_failed", (r.stderr or r.stdout).strip()[:400], 400)
            return {"ok": True, "output": r.stdout.strip()}

        if locked:
            with self.workspaces.acquire_lock(owner_id, workspace_id) as ws:
                return _exec(ws)
        ws = self.workspaces.get_workspace(owner_id, workspace_id)
        return _exec(ws)

    def read_audit(self, owner_id, workspace_id, limit=100, offset=0):
        ws = self.workspaces.get_workspace(owner_id, workspace_id)
        p = Path(ws["home"]) / "audit.jsonl"
        if not p.is_file():
            return {"entries": [], "total": 0, "limit": limit, "offset": offset}
        lines = [ln for ln in p.read_text(encoding="utf-8").splitlines() if ln.strip()]
        total = len(lines)
        sliced = lines[offset:offset + limit]
        entries = []
        for ln in sliced:
            try:
                entries.append(json.loads(ln))
            except Exception:
                entries.append({"raw": ln})
        return {"entries": entries, "total": total, "limit": limit, "offset": offset}

    def recover_on_startup(self):
        cleared = self.workspaces.clear_stale_locks()
        recovered = []
        for rf in self.runs_dir.glob("*.json"):
            try:
                r = json.loads(rf.read_text(encoding="utf-8"))
            except Exception:
                continue
            if r.get("status") == "running":
                r["status"] = "interrupted"
                r["finished_at"] = time.time()
                atomic_write_json(rf, r)
                recovered.append(r["id"])
        return {"cleared_locks": len(cleared), "interrupted_runs": recovered}
