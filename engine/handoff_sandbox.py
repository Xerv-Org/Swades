"""Hardened multi-tenant ephemeral handoff sandbox, quotas, rlimits, and TTL reaper."""

import json
import os
import resource
import shutil
import signal
import subprocess
import threading
import time
from pathlib import Path

SENSITIVE_ENV_PREFIXES = (
    "GROQ_",
    "OPENAI_",
    "ANTHROPIC_",
    "GEMINI_",
    "OPENROUTER_",
    "SWADES_AUTH_",
    "SWADES_API_TOKEN",
    "SWADES_JWT_SECRET",
    "SWADES_GOOGLE_",
    "GOOGLE_OAUTH_",
    "FIREBASE_",
    "NETUARK_",
    "AWS_",
    "RESEND_",
    "SWADES_SMTP_",
)


class QuotaExceededError(Exception):
    def __init__(self, message, status=507):
        super().__init__(message)
        self.status = status


def resolve_jailed_path(sandbox_root, requested_path):
    root_real = os.path.realpath(sandbox_root)
    req = str(requested_path or ".").strip() or "."
    cand = req if os.path.isabs(req) else os.path.join(root_real, req)
    target = os.path.realpath(cand)
    if target != root_real and not target.startswith(root_real + os.sep):
        raise PermissionError(f"Path escapes ephemeral workspace jail: {requested_path}")
    return Path(target)


def _dir_size_bytes(path):
    total = 0
    if not os.path.exists(path):
        return 0
    for dp, _, fns in os.walk(path, followlinks=False):
        for fn in fns:
            fp = os.path.join(dp, fn)
            if not os.path.islink(fp):
                try:
                    total += os.path.getsize(fp)
                except OSError:
                    pass
    return total


def build_sandboxed_subprocess_kwargs(sandbox_root, limits=None):
    root_p = Path(sandbox_root).resolve()
    sb_home = root_p / ".home"
    sb_tmp = root_p / ".tmp"
    sb_home.mkdir(parents=True, exist_ok=True)
    sb_tmp.mkdir(parents=True, exist_ok=True)

    safe_env = {}
    for k in ("PATH", "LANG", "LC_ALL", "TERM"):
        if k in os.environ:
            safe_env[k] = os.environ[k]
    safe_env["HOME"] = str(sb_home)
    safe_env["TMPDIR"] = str(sb_tmp)
    safe_env["PYTHONUNBUFFERED"] = "1"
    safe_env["SWADES_SANDBOX"] = "1"

    # Strip any sensitive keys if somehow injected
    for k in list(safe_env.keys()):
        if any(k.startswith(p) for p in SENSITIVE_ENV_PREFIXES):
            safe_env.pop(k, None)

    lim = limits or {}
    cpu_sec = int(lim.get("cpu_sec") or os.environ.get("SWADES_SANDBOX_CPU_SEC", "30"))
    mem_mb = int(lim.get("mem_mb") or os.environ.get("SWADES_SANDBOX_MEM_MB", "512"))
    fsize_mb = int(lim.get("fsize_mb") or os.environ.get("SWADES_SANDBOX_FSIZE_MB", "50"))
    nofile = int(lim.get("nofile") or os.environ.get("SWADES_SANDBOX_NOFILE", "128"))
    nproc = int(lim.get("nproc") or os.environ.get("SWADES_SANDBOX_NPROC", "64"))

    def _apply_rlimits():
        caps = [
            (resource.RLIMIT_CPU, (cpu_sec, cpu_sec)),
            (resource.RLIMIT_FSIZE, (fsize_mb * 1024 * 1024, fsize_mb * 1024 * 1024)),
            (resource.RLIMIT_NOFILE, (nofile, nofile)),
            (resource.RLIMIT_NPROC, (nproc, nproc)),
        ]
        mem_bytes = mem_mb * 1024 * 1024
        if hasattr(resource, "RLIMIT_AS"):
            caps.append((resource.RLIMIT_AS, (mem_bytes, mem_bytes)))
        elif hasattr(resource, "RLIMIT_DATA"):
            caps.append((resource.RLIMIT_DATA, (mem_bytes, mem_bytes)))
        for res_id, pair in caps:
            try:
                resource.setrlimit(res_id, pair)
            except (ValueError, OSError):
                pass

    return {
        "cwd": str(root_p),
        "env": safe_env,
        "start_new_session": True,
        "preexec_fn": _apply_rlimits if os.name == "posix" else None,
    }


def run_sandboxed_command(cmd, sandbox_root, timeout=45, limits=None):
    kw = build_sandboxed_subprocess_kwargs(sandbox_root, limits=limits)
    proc = subprocess.Popen(
        cmd,
        shell=isinstance(cmd, str),
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        stdin=subprocess.DEVNULL,
        text=True,
        **kw,
    )
    try:
        out, _ = proc.communicate(timeout=timeout)
        return proc.returncode, out, False
    except subprocess.TimeoutExpired:
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except OSError:
            proc.kill()
        out, _ = proc.communicate()
        return 124, out, True


class HandoffSandboxManager:
    def __init__(self, engine_home):
        self.engine_home = Path(engine_home).resolve()
        self.handoffs_dir = self.engine_home / "handoffs"
        self.handoffs_dir.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self._reaper_stop = threading.Event()

    def disk_quota_bytes(self):
        return int(os.environ.get("SWADES_HANDOFF_DISK_QUOTA_MB", "150")) * 1024 * 1024

    def global_quota_bytes(self):
        return int(os.environ.get("SWADES_HANDOFF_GLOBAL_QUOTA_MB", "1024")) * 1024 * 1024

    def ttl_seconds(self):
        return float(os.environ.get("SWADES_HANDOFF_TTL_HOURS", "72")) * 3600.0

    def handoff_dir(self, handoff_id):
        hid = str(handoff_id).strip()
        if not hid or "/" in hid or ".." in hid:
            raise PermissionError("invalid handoff_id")
        return self.handoffs_dir / hid

    def repo_dir(self, handoff_id):
        return self.handoff_dir(handoff_id) / "repo"

    def state_dir(self, handoff_id):
        return self.handoff_dir(handoff_id) / "state"

    def meta_path(self, handoff_id):
        return self.handoff_dir(handoff_id) / "meta.json"

    def check_quotas(self, incoming_bytes):
        if incoming_bytes > self.disk_quota_bytes():
            raise QuotaExceededError("handoff exceeds per-handoff disk quota", 507)
        total = _dir_size_bytes(self.handoffs_dir)
        if total + incoming_bytes > self.global_quota_bytes():
            raise QuotaExceededError("server handoff global storage quota exceeded", 507)

    def write_meta(self, handoff_id, meta):
        mp = self.meta_path(handoff_id)
        mp.parent.mkdir(parents=True, exist_ok=True)
        mp.write_text(json.dumps(meta, indent=2), encoding="utf-8")

    def read_meta(self, handoff_id):
        mp = self.meta_path(handoff_id)
        if not mp.is_file():
            return None
        return json.loads(mp.read_text(encoding="utf-8"))

    def wipe_handoff(self, handoff_id):
        hd = self.handoff_dir(handoff_id)
        freed = _dir_size_bytes(hd)
        if hd.exists():
            shutil.rmtree(hd, ignore_errors=True)
        return freed

    def reap_expired(self, now=None):
        ts = now if now is not None else time.time()
        ttl = self.ttl_seconds()
        reaped = []
        if not self.handoffs_dir.is_dir():
            return reaped
        for hd in list(self.handoffs_dir.iterdir()):
            if not hd.is_dir():
                continue
            mp = hd / "meta.json"
            if not mp.is_file():
                continue
            try:
                meta = json.loads(mp.read_text(encoding="utf-8"))
                status = meta.get("status", "active")
                updated = float(meta.get("updated_at") or meta.get("created_at") or 0)
                exp = float(meta.get("expires_at") or (updated + ttl))
                if status == "wiped" or ts >= exp:
                    shutil.rmtree(hd, ignore_errors=True)
                    reaped.append(hd.name)
            except Exception:
                pass
        return reaped

    def start_reaper(self, interval_sec=900):
        def _loop():
            while not self._reaper_stop.wait(interval_sec):
                try:
                    self.reap_expired()
                except Exception:
                    pass

        t = threading.Thread(target=_loop, daemon=True)
        t.start()
        return t
