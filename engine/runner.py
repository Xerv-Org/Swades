import fcntl
import io
import json
import mimetypes
import os
import re
import shutil
import signal
import subprocess
import sys
import threading
import time
import uuid
import zipfile
from pathlib import Path

from engine.git_ops import cleanup_worktree, create_worktree, get_diff, isolate_run_branch
from engine.profiles import discover_installed_plugins, resolve_profile
from engine.workspaces import WorkspaceError, atomic_write_json

SENSITIVE_ENV = frozenset({"SWADES_API_TOKEN", "SWADES_JWT_SECRET"})
MAX_ARTIFACTS = 100
MAX_RAW_BYTES = 25 * 1024 * 1024
SKIP_DIRS = frozenset({".git", "__pycache__", "node_modules"})
EXTRA_MIME = {
    ".md": "text/markdown",
    ".py": "text/x-python",
    ".ts": "text/typescript",
    ".tsx": "text/typescript",
    ".jsx": "text/javascript",
    ".svg": "image/svg+xml",
    ".csv": "text/csv",
    ".json": "application/json",
    ".html": "text/html",
}


def _guess_mime(path):
    ext = Path(path).suffix.lower()
    if ext in EXTRA_MIME:
        return EXTRA_MIME[ext]
    mt, _ = mimetypes.guess_type(str(path))
    return mt or "application/octet-stream"


def _snapshot_workspace(root):
    root_p = Path(root).resolve()
    snap = {}
    if not root_p.is_dir():
        return snap
    for cur, dirs, files in os.walk(root_p):
        dirs[:] = [d for d in dirs if d not in SKIP_DIRS and not d.startswith(".swades")]
        for fn in files:
            if fn.startswith(".swades"):
                continue
            fp = Path(cur) / fn
            try:
                st = fp.stat()
                rel = fp.relative_to(root_p).as_posix()
                snap[rel] = (st.st_mtime_ns, st.st_size)
            except OSError:
                pass
    return snap


def _diff_artifacts(root, before):
    after = _snapshot_workspace(root)
    out = []
    for rel in sorted(after.keys()):
        mtime_ns, size = after[rel]
        if rel not in before:
            out.append({"path": rel, "size": size, "mime": _guess_mime(rel), "action": "created"})
        elif before[rel] != (mtime_ns, size):
            out.append({"path": rel, "size": size, "mime": _guess_mime(rel), "action": "modified"})
        if len(out) >= MAX_ARTIFACTS:
            break
    return out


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
        self._on_complete = None

    def set_on_complete(self, fn):
        self._on_complete = fn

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

    def get_run_events(self, owner_id, run_id, since_id=0):
        run = self.get_run(owner_id, run_id)
        ep = Path(run["events_path"])
        rows = []
        if ep.is_file():
            for ln in ep.read_text(encoding="utf-8").splitlines():
                if not ln.strip():
                    continue
                try:
                    ev = json.loads(ln)
                    if int(ev.get("id", 0)) > int(since_id or 0):
                        rows.append(ev)
                except Exception:
                    pass
        return {"run": run, "events": rows}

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

    def _build_sub_env(self, ws, prof_info, run=None):
        env = {k: v for k, v in os.environ.items() if k not in SENSITIVE_ENV}
        env["AGENT_ROOT"] = (run or {}).get("worktree_path") or ws["root"]
        env["AGENT_HOME"] = ws["home"]
        env["AGENT_PLUGINS"] = ",".join(prof_info["plugins"])
        env["AGENT_PLUGIN_TOOLS"] = str(prof_info["plugin_tools"])
        env["SWADES_APPROVALS_FILE"] = str(self.workspaces.engine_home / "approvals.json")
        env["SWADES_VAULT_HOME"] = os.environ.get("SWADES_VAULT_HOME", str(Path.home() / ".react-agent"))
        env["SWADES_ENGINE_HOME"] = str(self.workspaces.engine_home)
        env["SWADES_OWNER_ID"] = ws["owner_id"]
        env["SWADES_WORKSPACE_ID"] = ws["id"]
        if ws.get("handoff_id"):
            env["SWADES_HANDOFF_SANDBOX_ROOT"] = ws["root"]
        env["SWADES_ROUTINE_DEPTH"] = str((run or {}).get("spawn_depth") or 0)
        env["SWADES_AGENT_EVENTS"] = "1"
        if run and run.get("id"):
            ctrl = Path(ws["home"]) / "runs" / f"{run['id']}.ctrl"
            ctrl.mkdir(parents=True, exist_ok=True)
            env["SWADES_CONTROL_DIR"] = str(ctrl)
        env["PYTHONUNBUFFERED"] = "1"
        env["PYTHONDONTWRITEBYTECODE"] = "1"
        if ws.get("budget_usd") is not None:
            env["AGENT_BUDGET"] = str(ws["budget_usd"])
        if os.environ.get("SWADES_CLOUD_MODE") == "1" and os.environ.get("SWADES_ALLOW_UNSANDBOXED") != "1":
            env["AGENT_SANDBOX"] = "bwrap"
        return env

    def _spawn_worker(self, run, ws, cli_args, sub_env, release_fn, pre_snap=None):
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
                        if ln.startswith("__SWADES_EV__:"):
                            try:
                                ev = json.loads(ln[len("__SWADES_EV__:"):])
                                self._handle_agent_event(run, ws, ev.get("type", ""), ev.get("data") or {})
                                continue
                            except Exception:
                                pass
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

                eff_root = run.get("worktree_path") or ws["root"]
                cur["diff_summary"] = get_diff(eff_root, ws.get("has_git", False))
                cur["artifacts"] = _diff_artifacts(eff_root, pre_snap or {}) if pre_snap is not None else []
                if run.get("worktree_path"):
                    wt_res = cleanup_worktree(ws["root"], run["worktree_path"], branch_name=run.get("git_branch"))
                    cur["git_branch"] = wt_res.get("branch", "")
                if run["mode"] == "plan" and rc == 0 and st in ("plan", "done"):
                    cur["status"] = "awaiting_approval"
                elif rc == 0:
                    cur["status"] = "done"
                else:
                    cur["status"] = "error"
                nm = cur.get("notify_mode") or "always"
                res_txt = str(cur.get("result") or "")
                if nm == "silent" or (nm == "on_change" and cur["status"] == "done" and ("[SILENT]" in res_txt or not res_txt.strip())):
                    cur["suppressed"] = True
                self._save_run(cur)
                ws_updates = {"active_run_id": ""}
                if cur.get("session_id"):
                    ws_updates["last_session_id"] = cur["session_id"]
                if cur.get("checkpoint_id"):
                    ws_updates["last_checkpoint_id"] = cur["checkpoint_id"]
                self.workspaces.update_workspace(run["owner_id"], ws["id"], **ws_updates)
                ev_type = "done" if cur["status"] in ("done", "awaiting_approval") else "error"
                self._emit_event(cur, ev_type, {"status": cur["status"], "exit_code": rc, "session_id": cur.get("session_id", ""), "result": cur.get("result", ""), "artifacts": cur["artifacts"], "suppressed": bool(cur.get("suppressed"))})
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
                if self._on_complete is not None:
                    try:
                        self._on_complete(self._load_run(run["id"]))
                    except Exception:
                        pass

        threading.Thread(target=worker, daemon=True).start()

    def _recent_context(self, owner_id, workspace_id, limit=6):
        items = []
        for rf in self.runs_dir.glob("*.json"):
            try:
                r = json.loads(rf.read_text(encoding="utf-8"))
                if r.get("owner_id") == owner_id and r.get("workspace_id") == workspace_id and r.get("status") in ("done", "awaiting_approval") and r.get("result"):
                    items.append(r)
            except Exception:
                pass
        items.sort(key=lambda x: x.get("created_at", 0))
        lines = []
        for r in items[-limit:]:
            lines.append(f"User: {str(r.get('prompt', ''))[:400]}")
            lines.append(f"Assistant: {str(r.get('result', ''))[:800]}")
        return "\n".join(lines)

    def list_runs(self, owner_id, workspace_id, limit=50):
        self.workspaces.get_workspace(owner_id, workspace_id)
        items = []
        for rf in self.runs_dir.glob("*.json"):
            try:
                r = json.loads(rf.read_text(encoding="utf-8"))
                if r.get("owner_id") == owner_id and r.get("workspace_id") == workspace_id:
                    items.append(r)
            except Exception:
                pass
        items.sort(key=lambda x: x.get("created_at", 0))
        return items[-max(1, min(200, int(limit or 50))):]

    def start_run(self, owner_id, workspace_id, prompt, mode="auto", profile="auto", plugins=None, continue_session="", isolate_branch=True, branch="", meta=None):
        if mode not in ("plan", "auto"):
            raise RunnerError("invalid_mode", "mode must be plan or auto", 400)
        if not str(prompt or "").strip():
            raise RunnerError("empty_prompt", "prompt is required", 400)
        run_id = uuid.uuid4().hex[:12]
        with self._lock:
            if len(self._procs) >= self.max_concurrent:
                raise RunnerError("concurrency_limit", "max concurrent runs reached", 429)
            self._procs[run_id] = None

        try:
            ws, release_fn = self._acquire_ws_run_lock(owner_id, workspace_id)
        except Exception:
            with self._lock:
                self._procs.pop(run_id, None)
            raise
        try:
            installed = discover_installed_plugins(self.plugin_dir)
            prof_info = resolve_profile(prompt, profile, ws, installed, requested_plugins=plugins)
            active_branch = ws.get("active_branch") or ""
            git_branch = ""
            worktree_path = ""
            has_git_repo = bool(ws.get("has_git")) or (Path(ws["root"]) / ".git").exists()
            if (meta or {}).get("git_isolation") == "worktree" and has_git_repo:
                slug = re.sub(r"[^a-z0-9_-]+", "-", str((meta or {}).get("routine_name") or "task").lower()).strip("-")[:24] or run_id
                wt_branch = f"swades/auto-{slug}-{int(time.time())}"
                wt_dir = Path(ws["home"]) / "worktrees" / run_id
                git_branch, worktree_path = create_worktree(ws["root"], wt_branch, wt_dir)
                active_branch = git_branch
            elif ws.get("has_git") and prof_info["profile"] in ("code", "hybrid") and mode == "auto" and isolate_branch:
                active_branch = isolate_run_branch(ws["root"], run_id, branch_name=branch or None)
                ws = self.workspaces.update_workspace(owner_id, workspace_id, active_branch=active_branch)

            cli_args = [f"--{mode}", "--json"]
            full_prompt = str(prompt)
            if continue_session:
                hist = self._recent_context(owner_id, workspace_id)
                if hist:
                    full_prompt = f"[Conversation History]\n{hist}\n\n[Current Request]\n{full_prompt}"
            cli_args.append(full_prompt)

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
                "artifacts": [],
                "events_path": str(self._events_path(ws["home"], run_id)),
                "created_at": time.time(),
                "finished_at": None,
                "source": (meta or {}).get("source", "user"),
                "routine_id": (meta or {}).get("routine_id", ""),
                "routine_name": (meta or {}).get("routine_name", ""),
                "target_mode": (meta or {}).get("target_mode", ""),
                "notify_mode": (meta or {}).get("notify_mode", "always"),
                "suppressed": bool((meta or {}).get("suppressed", False)),
                "git_branch": git_branch,
                "worktree_path": worktree_path,
                "spawn_depth": int((meta or {}).get("spawn_depth") or 0),
            }
            pre_snap = _snapshot_workspace(worktree_path or ws["root"])
            self._save_run(run)
            self.workspaces.update_workspace(owner_id, workspace_id, active_run_id=run_id)
            self._emit_event(run, "started", {
                "run_id": run_id,
                "resolved_profile": run["resolved_profile"],
                "resolved_plugins": run["resolved_plugins"],
                "branch": active_branch,
            })
            sub_env = self._build_sub_env(ws, prof_info, run=run)
            self._spawn_worker(run, ws, cli_args, sub_env, release_fn, pre_snap=pre_snap)
            return run
        except Exception:
            with self._lock:
                self._procs.pop(run_id, None)
            release_fn()
            raise

    def approve_run(self, owner_id, run_id):
        run = self.get_run(owner_id, run_id)
        if run.get("status") != "awaiting_approval":
            raise RunnerError("invalid_state", "run is not awaiting approval", 409)
        with self._lock:
            if len(self._procs) >= self.max_concurrent:
                raise RunnerError("concurrency_limit", "max concurrent runs reached", 429)
            self._procs[run_id] = None
        try:
            ws, release_fn = self._acquire_ws_run_lock(owner_id, run["workspace_id"])
        except Exception:
            with self._lock:
                self._procs.pop(run_id, None)
            raise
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
            pre_snap = _snapshot_workspace(ws["root"])
            self._emit_event(run, "started", {"run_id": run_id, "approved": True, "session_id": run.get("session_id", "")})
            self._spawn_worker(run, ws, cli_args, self._build_sub_env(ws, prof_info), release_fn, pre_snap=pre_snap)
            return run
        except Exception:
            with self._lock:
                self._procs.pop(run_id, None)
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

    def list_artifacts(self, owner_id, workspace_id):
        ws = self.workspaces.get_workspace(owner_id, workspace_id)
        snap = _snapshot_workspace(ws["root"])
        items = []
        for rel in sorted(snap.keys()):
            mtime_ns, size = snap[rel]
            items.append({"path": rel, "size": size, "mime": _guess_mime(rel), "mtime": mtime_ns / 1e9})
        return items

    def read_artifact_raw(self, owner_id, workspace_id, rel_path):
        ws = self.workspaces.get_workspace(owner_id, workspace_id)
        rel = str(rel_path or "").strip()
        if not rel or Path(rel).is_absolute() or ".." in Path(rel).parts:
            raise RunnerError("invalid_path", "invalid artifact path", 400)
        root_r = Path(ws["root"]).resolve()
        target = (root_r / rel).resolve()
        if root_r not in target.parents:
            raise RunnerError("forbidden_path", "path escapes workspace root", 403)
        if not target.exists():
            raise RunnerError("not_found", f"artifact {rel} not found", 404)
        if not target.is_file():
            raise RunnerError("invalid_path", "artifact path is not a file", 400)
        if target.stat().st_size > MAX_RAW_BYTES:
            raise RunnerError("payload_too_large", "artifact exceeds 25 MB limit", 413)
        return target.read_bytes(), _guess_mime(target), target.name

    def build_artifact_archive(self, owner_id, workspace_id):
        ws = self.workspaces.get_workspace(owner_id, workspace_id)
        root_r = Path(ws["root"]).resolve()
        snap = _snapshot_workspace(root_r)
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
            for rel in sorted(snap.keys()):
                fp = (root_r / rel).resolve()
                if root_r in fp.parents and fp.is_file():
                    zf.write(fp, arcname=rel)
        return buf.getvalue(), ws["id"]

    def _agents_dir(self, ws_home):
        d = Path(ws_home) / "agents"
        d.mkdir(parents=True, exist_ok=True)
        return d

    def _safe_agent_id(self, agent_id):
        aid = str(agent_id or "").strip()
        if not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", aid):
            raise RunnerError("invalid_agent_id", "invalid agent_id", 400)
        return aid

    def _handle_agent_event(self, run, ws, ev_type, data):
        aid = str(data.get("agent_id") or data.get("to_id") or "root")
        payload = {**data, "workspace_id": ws["id"], "run_id": run["id"]}
        if aid != "root" and re.fullmatch(r"[A-Za-z0-9_-]{1,64}", aid):
            adir = self._agents_dir(ws["home"])
            meta_p = adir / f"{aid}.json"
            ev_p = adir / f"{aid}.events.jsonl"
            try:
                cur = json.loads(meta_p.read_text(encoding="utf-8")) if meta_p.is_file() else {}
            except Exception:
                cur = {}
            now = data.get("ts") or time.time()
            if ev_type == "agent_spawned":
                cur.update({
                    "agent_id": aid,
                    "parent_id": data.get("parent_id", "root"),
                    "workspace_id": ws["id"],
                    "run_id": run["id"],
                    "name": data.get("name", aid),
                    "role": data.get("role", "Specialist"),
                    "mission": data.get("mission", ""),
                    "task": data.get("task", ""),
                    "isolate": bool(data.get("isolate", False)),
                    "read_only": bool(data.get("read_only", False)),
                    "depth": int(data.get("depth", 1)),
                    "status": "running",
                    "last_preview": data.get("task", "")[:120],
                    "started_at": now,
                    "updated_at": now,
                    "duration_ms": 0,
                    "unread_count": 1,
                })
            elif ev_type == "agent_status":
                cur["status"] = data.get("status", cur.get("status", "running"))
                if data.get("preview"):
                    cur["last_preview"] = str(data["preview"])[:160]
                cur["updated_at"] = now
            elif ev_type == "agent_chunk":
                cur["updated_at"] = now
                cur["unread_count"] = int(cur.get("unread_count", 0)) + 1
                if data.get("stream") == "assistant" and data.get("text"):
                    cur["last_preview"] = str(data["text"]).strip().splitlines()[0][:140]
            elif ev_type == "agent_message":
                cur["updated_at"] = now
                cur["unread_count"] = int(cur.get("unread_count", 0)) + 1
                cur["last_preview"] = f"{data.get('from_name', 'Msg')}: {str(data.get('text', ''))[:100]}"
            elif ev_type == "agent_done":
                cur["status"] = data.get("status", "completed")
                cur["duration_ms"] = int(data.get("duration_ms", 0))
                cur["merge_conflicts"] = bool(data.get("merge_conflicts", False))
                if data.get("summary"):
                    cur["last_preview"] = str(data["summary"]).strip().splitlines()[0][:140]
                cur["updated_at"] = now
                cur["unread_count"] = int(cur.get("unread_count", 0)) + 1
            if cur:
                atomic_write_json(meta_p, cur)
            with open(ev_p, "a", encoding="utf-8") as f:
                f.write(json.dumps({"type": ev_type, "data": payload}, ensure_ascii=False) + "\n")
        self._emit_event(run, ev_type, payload)

    def list_agents(self, owner_id, workspace_id):
        ws = self.workspaces.get_workspace(owner_id, workspace_id)
        adir = self._agents_dir(ws["home"])
        items = []
        for p in adir.glob("*.json"):
            try:
                items.append(json.loads(p.read_text(encoding="utf-8")))
            except Exception:
                pass
        items.sort(key=lambda x: x.get("started_at", 0))
        return items

    def get_agent(self, owner_id, workspace_id, agent_id):
        ws = self.workspaces.get_workspace(owner_id, workspace_id)
        aid = self._safe_agent_id(agent_id)
        adir = self._agents_dir(ws["home"])
        meta_p = adir / f"{aid}.json"
        if not meta_p.is_file():
            raise RunnerError("not_found", f"agent {aid} not found", 404)
        meta = json.loads(meta_p.read_text(encoding="utf-8"))
        if meta.get("unread_count"):
            meta["unread_count"] = 0
            atomic_write_json(meta_p, meta)
        ev_p = adir / f"{aid}.events.jsonl"
        transcript = []
        if ev_p.is_file():
            for ln in ev_p.read_text(encoding="utf-8").splitlines():
                if ln.strip():
                    try:
                        transcript.append(json.loads(ln))
                    except Exception:
                        pass
        return {**meta, "transcript": transcript}

    def _write_control(self, ws, run_id, payload):
        ctrl = Path(ws["home"]) / "runs" / f"{run_id}.ctrl"
        ctrl.mkdir(parents=True, exist_ok=True)
        fn = ctrl / f"{int(time.time() * 1000)}_{uuid.uuid4().hex[:6]}.json"
        atomic_write_json(fn, payload)

    def message_agent(self, owner_id, workspace_id, agent_id, message, mode="steer"):
        ws = self.workspaces.get_workspace(owner_id, workspace_id)
        aid = self._safe_agent_id(agent_id)
        msg = str(message or "").strip()
        if not msg:
            raise RunnerError("empty_message", "message is required", 400)
        mode = "queue" if mode == "queue" else "steer"
        adir = self._agents_dir(ws["home"])
        meta_p = adir / f"{aid}.json"
        if aid != "root" and not meta_p.is_file():
            raise RunnerError("not_found", f"agent {aid} not found", 404)
        active_rid = ws.get("active_run_id") or ""
        with self._lock:
            is_live = bool(active_rid and active_rid in self._procs and self._procs[active_rid] is not None and self._procs[active_rid].poll() is None)
        if is_live:
            self._write_control(ws, active_rid, {"action": "message", "agent_id": aid, "message": msg, "mode": mode})
            run = self._load_run(active_rid)
            self._handle_agent_event(run, ws, "agent_message", {
                "from_id": "user", "from_name": "You", "to_id": aid, "to_name": aid,
                "agent_id": aid, "mode": mode, "text": msg, "ts": time.time(),
            })
            return {"ok": True, "delivered": mode, "run_id": active_rid, "woke_idle": False}
        meta = json.loads(meta_p.read_text(encoding="utf-8")) if meta_p.is_file() else {}
        if meta_p.is_file():
            ev_p = adir / f"{aid}.events.jsonl"
            with open(ev_p, "a", encoding="utf-8") as f:
                f.write(json.dumps({"type": "agent_message", "data": {"from_id": "user", "from_name": "You", "to_id": aid, "agent_id": aid, "mode": mode, "text": msg, "ts": time.time()}}, ensure_ascii=False) + "\n")
        follow = f"[Direct follow-up to subagent {meta.get('name', aid)} ({meta.get('role', 'Specialist')}) — prior task: {meta.get('task', '')}]\n{msg}"
        run = self.start_run(owner_id, workspace_id, follow, continue_session=ws.get("last_session_id") or "")
        return {"ok": True, "delivered": "new_run", "run_id": run["id"], "woke_idle": True}

    def stop_agent(self, owner_id, workspace_id, agent_id):
        ws = self.workspaces.get_workspace(owner_id, workspace_id)
        aid = self._safe_agent_id(agent_id)
        active_rid = ws.get("active_run_id") or ""
        with self._lock:
            is_live = bool(active_rid and active_rid in self._procs and self._procs[active_rid] is not None and self._procs[active_rid].poll() is None)
        if is_live:
            self._write_control(ws, active_rid, {"action": "stop", "agent_id": aid})
        meta_p = self._agents_dir(ws["home"]) / f"{aid}.json"
        if meta_p.is_file():
            meta = json.loads(meta_p.read_text(encoding="utf-8"))
            meta["status"] = "stopped"
            meta["updated_at"] = time.time()
            atomic_write_json(meta_p, meta)
            return meta
        return {"agent_id": aid, "status": "stopped"}

    def get_plan(self, owner_id, workspace_id):
        from engine.plan_state import PlanStore
        ws = self.workspaces.get_workspace(owner_id, workspace_id)
        return PlanStore(Path(ws["home"]) / "plan.json").get_plan()

    def clear_plan(self, owner_id, workspace_id):
        from engine.plan_state import PlanStore
        ws = self.workspaces.get_workspace(owner_id, workspace_id)
        PlanStore(Path(ws["home"]) / "plan.json").clear_plan()
        return {"ok": True, "plan": None}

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
