import os
import re
import subprocess
from pathlib import Path

BRANCH_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._/-]{0,127}$")
MAX_DIFF_BYTES = 256 * 1024


class GitError(Exception):
    def __init__(self, code, message, status=400):
        super().__init__(message)
        self.code = code
        self.message = message
        self.status = status


def _scrubbed_git_env():
    keep = ("PATH", "HOME", "LANG", "LC_ALL", "TMPDIR", "TEMP", "SSH_AUTH_SOCK")
    env = {k: os.environ[k] for k in keep if k in os.environ}
    env["GIT_TERMINAL_PROMPT"] = "0"
    return env


def _git(cwd, *args, timeout=60):
    return subprocess.run(
        ["git", *args],
        cwd=str(cwd),
        env=_scrubbed_git_env(),
        capture_output=True,
        text=True,
        timeout=timeout,
        shell=False,
        stdin=subprocess.DEVNULL,
    )


def validate_repo_url(url):
    u = str(url or "").strip()
    if not (u.startswith("https://") or u.startswith("git@")):
        raise GitError("invalid_repo_url", "only https:// and git@ repo URLs are allowed", 400)
    return u


def validate_branch(name):
    b = str(name or "").strip()
    if not BRANCH_RE.fullmatch(b) or ".." in b or b.startswith("-"):
        raise GitError("invalid_branch", f"invalid branch name: {b}", 400)
    return b


def bootstrap_repo(root, repo_url="", init_git=False):
    root_p = Path(root)
    if repo_url:
        u = validate_repo_url(repo_url)
        done = subprocess.run(
            ["git", "clone", "--", u, str(root_p)],
            env=_scrubbed_git_env(),
            capture_output=True,
            text=True,
            timeout=120,
            shell=False,
            stdin=subprocess.DEVNULL,
        )
        if done.returncode != 0:
            raise GitError("git_clone_failed", (done.stderr or done.stdout).strip()[:400], 400)
        br = _git(root_p, "rev-parse", "--abbrev-ref", "HEAD")
        base = br.stdout.strip() if br.returncode == 0 else "main"
        return True, base
    if init_git:
        if not (root_p / ".git").exists():
            _git(root_p, "init", "-b", "main")
        br = _git(root_p, "rev-parse", "--abbrev-ref", "HEAD")
        return True, (br.stdout.strip() if br.returncode == 0 else "main")
    return False, ""


def isolate_run_branch(root, run_id, branch_name=None):
    target = validate_branch(branch_name or f"swades/{run_id}")
    chk = _git(root, "rev-parse", "--verify", target)
    if chk.returncode == 0:
        res = _git(root, "checkout", "--", target)
    else:
        res = _git(root, "checkout", "-b", target)
        if res.returncode != 0:
            res = _git(root, "checkout", "--orphan", target)
    if res.returncode != 0:
        raise GitError("git_branch_failed", (res.stderr or res.stdout).strip()[:400], 500)
    return target


def create_worktree(root, branch_name, worktree_path):
    target = validate_branch(branch_name)
    wt = Path(worktree_path)
    wt.parent.mkdir(parents=True, exist_ok=True)
    res = _git(root, "worktree", "add", "-b", target, str(wt), "HEAD")
    if res.returncode != 0:
        raise GitError("git_worktree_failed", (res.stderr or res.stdout).strip()[:400], 500)
    return target, str(wt)


def cleanup_worktree(root, worktree_path, branch_name=None):
    wt = Path(worktree_path)
    if not wt.exists():
        return {"kept": False, "branch": branch_name or ""}
    st = _git(wt, "status", "--short")
    dirty = bool((st.stdout or "").strip())
    if dirty:
        _git(wt, "add", "-A")
        _git(wt, "-c", "user.name=Swades", "-c", "user.email=swades@local", "commit", "-m", "swades: auto-routine changes")
    ahead = _git(root, "rev-list", "--count", f"HEAD..{branch_name}") if branch_name else None
    has_commits = bool(ahead and ahead.returncode == 0 and int((ahead.stdout or "0").strip() or "0") > 0)
    _git(root, "worktree", "remove", "--force", str(wt))
    if not dirty and not has_commits and branch_name:
        _git(root, "branch", "-D", branch_name)
        return {"kept": False, "branch": ""}
    return {"kept": True, "branch": branch_name or ""}


def get_diff(root, has_git):
    if not has_git or not (Path(root) / ".git").exists():
        return {"has_git": False, "diff": None, "stat": None, "truncated": False}
    st = _git(root, "status", "--short")
    df = _git(root, "diff", "HEAD")
    if df.returncode != 0:
        df = _git(root, "diff")
    raw = df.stdout or ""
    raw_b = raw.encode("utf-8", "replace")
    truncated = len(raw_b) > MAX_DIFF_BYTES
    if truncated:
        raw = raw_b[:MAX_DIFF_BYTES].decode("utf-8", "replace")
    return {"has_git": True, "diff": raw, "stat": (st.stdout or "").strip(), "truncated": truncated}


def sync_repo(root, has_git, action, branch="", message=""):
    if not has_git or not (Path(root) / ".git").exists():
        raise GitError("no_git_repo", "workspace has no git repository", 400)
    act = str(action or "")
    if act == "fetch":
        r = _git(root, "fetch", "--all")
    elif act == "pull_ff":
        r = _git(root, "pull", "--ff-only")
    elif act == "checkout":
        r = _git(root, "checkout", "--", validate_branch(branch))
    elif act == "commit":
        _git(root, "add", "-A")
        msg = str(message or "Swades update").strip()[:200]
        r = _git(root, "commit", "-m", msg)
    elif act == "push":
        args = ["push", "origin"]
        if branch:
            args.append(validate_branch(branch))
        r = _git(root, *args)
    else:
        raise GitError("invalid_action", f"unsupported git sync action: {act}", 400)
    return {"ok": r.returncode == 0, "returncode": r.returncode, "stdout": r.stdout[-4000:], "stderr": r.stderr[-4000:]}
