import contextlib
import fcntl
import json
import os
import re
import shutil
import threading
import time
import uuid
from pathlib import Path

ID_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,63}$")


class WorkspaceError(Exception):
    def __init__(self, code, message, status=400, details=None):
        super().__init__(message)
        self.code = code
        self.message = message
        self.status = status
        self.details = details or {}


def atomic_write_json(path, data):
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.parent / f"{p.name}.tmp.{os.getpid()}.{threading.get_ident()}"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, p)


class WorkspaceStore:
    def __init__(self, install_dir, engine_home=None, workspaces_dir=None, state_dir=None):
        self.install_dir = Path(install_dir).resolve()
        self.engine_home = Path(engine_home or os.environ.get("SWADES_ENGINE_HOME") or (Path.home() / ".swades_engine")).resolve()
        self.workspaces_dir = Path(workspaces_dir or os.environ.get("SWADES_WORKSPACES_DIR") or (self.engine_home / "workspaces")).resolve()
        self.state_dir = Path(state_dir or os.environ.get("SWADES_STATE_DIR") or (self.engine_home / "state")).resolve()
        self._reg_lock = threading.Lock()
        self._ws_locks = {}
        self._ws_locks_guard = threading.Lock()

    def _validate_id(self, val, label="workspace_id"):
        s = str(val or "").strip()
        if not ID_RE.fullmatch(s):
            raise WorkspaceError("invalid_id", f"invalid {label}", 400)
        return s

    def _safe_child(self, base, *parts):
        base_r = Path(base).resolve()
        target = base_r.joinpath(*parts).resolve()
        if target == base_r or base_r not in target.parents:
            raise WorkspaceError("path_escape", "path escapes owner root", 400)
        if target == self.install_dir or self.install_dir in target.parents or target in self.install_dir.parents:
            raise WorkspaceError("path_conflict", "workspace path overlaps swades install", 400)
        return target

    def _reg_path(self, owner_id):
        owner = self._validate_id(owner_id, "owner_id")
        return self.engine_home / "owners" / owner / "workspaces.json"

    def _load_reg(self, owner_id):
        p = self._reg_path(owner_id)
        if not p.is_file():
            return {}
        try:
            data = json.loads(p.read_text(encoding="utf-8"))
            return data if isinstance(data, dict) else {}
        except Exception:
            return {}

    def _save_reg(self, owner_id, data):
        atomic_write_json(self._reg_path(owner_id), data)

    def list_workspaces(self, owner_id):
        with self._reg_lock:
            reg = self._load_reg(owner_id)
            return sorted(reg.values(), key=lambda x: x.get("updated_at", 0), reverse=True)

    def get_workspace(self, owner_id, workspace_id):
        wid = self._validate_id(workspace_id)
        with self._reg_lock:
            reg = self._load_reg(owner_id)
            ws = reg.get(wid)
            if not ws:
                raise WorkspaceError("not_found", f"workspace {wid} not found", 404)
            return dict(ws)

    def create_workspace(self, owner_id, name="", workspace_id=None, default_profile="auto", repo_url="", init_git=False, budget_usd=None, custom_root=None, custom_home=None, handoff_id=""):
        owner = self._validate_id(owner_id, "owner_id")
        wid = self._validate_id(workspace_id) if workspace_id else uuid.uuid4().hex[:12]
        prof = str(default_profile or "auto")
        if prof not in ("auto", "code", "bot"):
            raise WorkspaceError("invalid_profile", "default_profile must be auto, code, or bot", 400)
        root = Path(custom_root).resolve() if custom_root else self._safe_child(self.workspaces_dir, owner, wid)
        home = Path(custom_home).resolve() if custom_home else self._safe_child(self.state_dir, owner, wid)
        if custom_root:
            if self.engine_home not in root.parents:
                raise WorkspaceError("path_escape", "custom_root must be inside engine_home", 400)
        if custom_home:
            if self.engine_home not in home.parents:
                raise WorkspaceError("path_escape", "custom_home must be inside engine_home", 400)
        with self._reg_lock:
            reg = self._load_reg(owner)
            if wid in reg:
                raise WorkspaceError("already_exists", f"workspace {wid} already exists", 409)
            root.mkdir(parents=True, exist_ok=True)
            home.mkdir(parents=True, exist_ok=True)
            now = time.time()
            rec = {
                "id": wid,
                "owner_id": owner,
                "name": str(name or wid)[:120],
                "default_profile": prof,
                "root": str(root),
                "home": str(home),
                "has_git": bool(init_git and not repo_url),
                "repo_url": str(repo_url or ""),
                "base_branch": "",
                "active_branch": "",
                "last_session_id": "",
                "last_checkpoint_id": "",
                "active_run_id": "",
                "handoff_id": str(handoff_id or ""),
                "budget_usd": float(budget_usd) if budget_usd is not None else None,
                "created_at": now,
                "updated_at": now,
            }
            reg[wid] = rec
            self._save_reg(owner, reg)
            return dict(rec)

    def update_workspace(self, owner_id, workspace_id, **fields):
        wid = self._validate_id(workspace_id)
        with self._reg_lock:
            reg = self._load_reg(owner_id)
            ws = reg.get(wid)
            if not ws:
                raise WorkspaceError("not_found", f"workspace {wid} not found", 404)
            ws.update(fields)
            ws["updated_at"] = time.time()
            reg[wid] = ws
            self._save_reg(owner_id, reg)
            return dict(ws)

    def delete_workspace(self, owner_id, workspace_id):
        wid = self._validate_id(workspace_id)
        with self._reg_lock:
            reg = self._load_reg(owner_id)
            ws = reg.get(wid)
            if not ws:
                raise WorkspaceError("not_found", f"workspace {wid} not found", 404)
            if ws.get("active_run_id"):
                raise WorkspaceError("workspace_busy", "cannot delete workspace with active run", 409, {"active_run_id": ws["active_run_id"]})
            reg.pop(wid, None)
            self._save_reg(owner_id, reg)
        shutil.rmtree(ws["root"], ignore_errors=True)
        shutil.rmtree(ws["home"], ignore_errors=True)
        return {"deleted": True, "id": wid}

    def _mem_lock(self, owner_id, workspace_id):
        key = (owner_id, workspace_id)
        with self._ws_locks_guard:
            lk = self._ws_locks.get(key)
            if lk is None:
                lk = threading.Lock()
                self._ws_locks[key] = lk
            return lk

    @contextlib.contextmanager
    def acquire_lock(self, owner_id, workspace_id):
        ws = self.get_workspace(owner_id, workspace_id)
        mem = self._mem_lock(owner_id, workspace_id)
        if not mem.acquire(blocking=False):
            cur = self.get_workspace(owner_id, workspace_id)
            raise WorkspaceError("workspace_busy", "workspace already has an active run", 409, {"active_run_id": cur.get("active_run_id") or ""})
        lock_file = Path(ws["home"]) / ".workspace.lock"
        lock_file.parent.mkdir(parents=True, exist_ok=True)
        fd = open(lock_file, "a+", encoding="utf-8")
        try:
            try:
                fcntl.flock(fd.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                cur = self.get_workspace(owner_id, workspace_id)
                raise WorkspaceError("workspace_busy", "workspace lock held", 409, {"active_run_id": cur.get("active_run_id") or ""})
            yield ws
        finally:
            try:
                fcntl.flock(fd.fileno(), fcntl.LOCK_UN)
            finally:
                fd.close()
                mem.release()

    def clear_stale_locks(self):
        owners_dir = self.engine_home / "owners"
        if not owners_dir.is_dir():
            return []
        cleared = []
        for reg_file in owners_dir.glob("*/workspaces.json"):
            try:
                reg = json.loads(reg_file.read_text(encoding="utf-8"))
            except Exception:
                continue
            changed = False
            for wid, ws in reg.items():
                if ws.get("active_run_id"):
                    cleared.append((ws.get("owner_id", reg_file.parent.name), wid, ws["active_run_id"]))
                    ws["active_run_id"] = ""
                    ws["updated_at"] = time.time()
                    changed = True
            if changed:
                atomic_write_json(reg_file, reg)
        return cleared
