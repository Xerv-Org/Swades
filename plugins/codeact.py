import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

VERSION = "1.0"

PROMPT = (
    "Use the python tool to execute Python code in a persistent session. Use print() to see output. "
    "Write code to compute, filter, or process multi-step tasks in one turn. "
    "For shell/CLI commands (git, bash, compilers), use subprocess.run(cmd, shell=True, capture_output=True, text=True) and print(r.stdout, r.stderr)."
)

_WORKER = r"""
import builtins, io, json, os, sys, traceback
from pathlib import Path

ROOT = Path(os.getcwd()).resolve()
_orig_open = builtins.open

def _safe_path(p):
    if isinstance(p, int):
        return p
    rp = (ROOT / p).resolve() if not Path(os.fspath(p)).is_absolute() else Path(os.fspath(p)).resolve()
    if rp != ROOT and ROOT not in rp.parents:
        raise PermissionError(f"path outside AGENT_ROOT: {p}")
    return p

def _guarded_open(file, *a, **kw):
    return _orig_open(_safe_path(file), *a, **kw)

builtins.open = _guarded_open
scope = {"__builtins__": builtins}

for line in sys.stdin:
    req = json.loads(line)
    buf_out, buf_err = io.StringIO(), io.StringIO()
    old_out, old_err = sys.stdout, sys.stderr
    try:
        sys.stdout, sys.stderr = buf_out, buf_err
        exec(req["code"], scope)
    except (Exception, SystemExit):
        traceback.print_exc(file=buf_err)
    finally:
        sys.stdout, sys.stderr = old_out, old_err
    sys.stdout.write(json.dumps({"out": buf_out.getvalue(), "err": buf_err.getvalue()}) + "\n")
    sys.stdout.flush()
"""


def setup(api):
    cfg = api.cfg
    limit = api.num("CODEACT_CHARS", 8000)
    timeout = api.num("AGENT_RUN_TIMEOUT", 180)
    state = {"proc": None}

    def _scrub_env():
        keep = getattr(cfg, "run_env", None) or frozenset({"PATH", "HOME", "LANG", "LC_ALL", "TERM", "TMPDIR", "TEMP", "SYSTEMROOT", "VIRTUAL_ENV"})
        return {k: v for k, v in os.environ.items() if k in keep}

    def _cmd():
        root = str(Path(cfg.root).resolve())
        base = [sys.executable, "-u", "-c", _WORKER]
        sb = getattr(cfg, "sandbox", "auto")
        exe = shutil.which("bwrap")
        if sb == "off" or not exe:
            if sb == "bwrap" and not exe:
                raise api.ToolError("AGENT_SANDBOX=bwrap but bwrap is not installed")
            return base
        args = [exe, "--ro-bind", "/", "/", "--dev", "/dev", "--proc", "/proc", "--tmpfs", "/tmp", "--bind", root, root, "--unshare-pid", "--unshare-ipc", "--unshare-uts", "--die-with-parent", "--chdir", root]
        if not getattr(cfg, "sandbox_net", True):
            args.append("--unshare-net")
        if sb == "bwrap":
            return args + base
        try:
            if subprocess.run([*args, "true"], capture_output=True, timeout=10, stdin=subprocess.DEVNULL).returncode == 0:
                return args + base
        except (OSError, subprocess.SubprocessError):
            pass
        return base

    def _ensure():
        p = state["proc"]
        if p is not None and p.poll() is None:
            return p
        p = subprocess.Popen(_cmd(), cwd=str(cfg.root), env=_scrub_env(), stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        state["proc"] = p
        return p

    def close():
        p = state["proc"]
        if p is not None and p.poll() is None:
            p.terminate()
            try:
                p.wait(timeout=2)
            except subprocess.TimeoutExpired:
                p.kill()
        state["proc"] = None

    def execute(a):
        code = str(a["code"])
        p = _ensure()
        try:
            p.stdin.write(json.dumps({"code": code}) + "\n")
            p.stdin.flush()
            line = p.stdout.readline()
            if not line:
                err = p.stderr.read() if p.stderr else ""
                close()
                raise api.ToolError(err.strip() or "codeact worker exited")
            res = json.loads(line)
        except api.ToolError:
            raise
        except Exception as exc:
            close()
            raise api.ToolError(f"codeact failed ({timeout}s): {exc}")
        out, err = res.get("out", ""), res.get("err", "")
        combined = (out + ("\nSTDERR:\n" + err if err else "")).strip()
        return api.clip(combined, limit) if combined else "(executed with no output)"

    api.tool("python", "Execute Python code in a persistent session. Output from print() is returned.", {"code": api.need()}, execute)
    api.prompt(PROMPT)
    api.on_exit(close)
