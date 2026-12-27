"""Deterministic workspace delta packing, tar-slip-safe unpacking, and zero-clobber PC apply."""

import datetime
import difflib
import fnmatch
import gzip
import hashlib
import io
import json
import os
import re
import shutil
import socket
import subprocess
import tarfile
import tempfile
import uuid
from pathlib import Path

HARD_EXCLUDED_DIRS = frozenset({
    ".git",
    "node_modules",
    ".venv",
    "venv",
    "env",
    "__pycache__",
    ".pytest_cache",
    ".mypy_cache",
    ".next",
    ".nuxt",
    "dist",
    "build",
    "target",
    ".gradle",
    ".idea",
    ".DS_Store",
    ".swades_backup",
})

DEFAULT_MAX_FILE_BYTES = 10 * 1024 * 1024
DEFAULT_MAX_BUNDLE_BYTES = 100 * 1024 * 1024


class PackError(Exception):
    pass


class SecurityError(PackError):
    pass


def _max_file_bytes():
    return int(os.environ.get("SWADES_HANDOFF_MAX_FILE_BYTES", DEFAULT_MAX_FILE_BYTES))


def _max_bundle_bytes():
    return int(os.environ.get("SWADES_HANDOFF_MAX_BUNDLE_BYTES", DEFAULT_MAX_BUNDLE_BYTES))


def _sha256_bytes(data):
    return hashlib.sha256(data).hexdigest()


def _sha256_file(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        while True:
            chunk = f.read(65536)
            if not chunk:
                break
            h.update(chunk)
    return h.hexdigest()


def _is_binary_bytes(data):
    return b"\x00" in data[:8192]


def _load_swadesignore(root):
    p = Path(root) / ".swadesignore"
    if not p.is_file():
        return []
    pats = []
    for ln in p.read_text(encoding="utf-8", errors="replace").splitlines():
        s = ln.strip()
        if s and not s.startswith("#"):
            pats.append(s.rstrip("/"))
    return pats


def _is_ignored(rel_posix, ignore_pats):
    parts = rel_posix.split("/")
    if any(part in HARD_EXCLUDED_DIRS for part in parts):
        return True
    if rel_posix == ".swades_handoff.json":
        return True
    for pat in ignore_pats:
        if fnmatch.fnmatch(rel_posix, pat) or any(fnmatch.fnmatch(part, pat) for part in parts):
            return True
    return False


def _git_run(root, args, text=True):
    return subprocess.run(
        ["git", *args],
        cwd=str(root),
        capture_output=True,
        text=text,
        stdin=subprocess.DEVNULL,
        timeout=15,
    )


def _detect_git(root):
    r = _git_run(root, ["rev-parse", "--is-inside-work-tree"])
    if r.returncode != 0 or r.stdout.strip() != "true":
        return None
    branch = _git_run(root, ["rev-parse", "--abbrev-ref", "HEAD"]).stdout.strip() or "detached"
    head = _git_run(root, ["rev-parse", "HEAD"])
    head_sha = head.stdout.strip() if head.returncode == 0 else None
    rem = _git_run(root, ["remote", "get-url", "origin"])
    remote_url = rem.stdout.strip() if rem.returncode == 0 else None
    staged = _git_run(root, ["diff", "--cached", "--binary"], text=False).stdout
    unstaged = _git_run(root, ["diff", "--binary"], text=False).stdout
    return {
        "remote_url": remote_url,
        "branch": branch,
        "head_sha": head_sha,
        "had_staged": bool(staged),
        "had_unstaged": bool(unstaged),
        "staged_bytes": staged,
        "unstaged_bytes": unstaged,
        "staged_patch_sha256": _sha256_bytes(staged) if staged else None,
        "unstaged_patch_sha256": _sha256_bytes(unstaged) if unstaged else None,
    }


def _collect_workspace_files(root):
    root_p = Path(root).resolve()
    ignore_pats = _load_swadesignore(root_p)
    git_info = _detect_git(root_p)
    candidates = []
    if git_info is not None:
        tracked = _git_run(root_p, ["ls-files", "-z"], text=False)
        untracked = _git_run(root_p, ["ls-files", "--others", "--exclude-standard", "-z"], text=False)
        seen = set()
        for raw in (tracked.stdout or b"").split(b"\x00") + (untracked.stdout or b"").split(b"\x00"):
            if not raw:
                continue
            rel = raw.decode("utf-8", "replace").replace("\\", "/").strip("/")
            if rel and rel not in seen and not _is_ignored(rel, ignore_pats):
                fp = root_p / rel
                if fp.is_file() and not fp.is_symlink():
                    seen.add(rel)
                    candidates.append(rel)
    else:
        for dirpath, dirnames, filenames in os.walk(root_p, followlinks=False):
            dirnames[:] = sorted(
                d for d in dirnames
                if d not in HARD_EXCLUDED_DIRS and not _is_ignored(
                    Path(dirpath, d).relative_to(root_p).as_posix(), ignore_pats
                )
            )
            for fn in sorted(filenames):
                fp = Path(dirpath) / fn
                if fp.is_symlink():
                    continue
                rel = fp.relative_to(root_p).as_posix()
                if not _is_ignored(rel, ignore_pats):
                    candidates.append(rel)
    candidates.sort()
    return root_p, git_info, candidates


def _add_bytes_to_tar(tf, arcname, data, mode=0o644):
    ti = tarfile.TarInfo(name=arcname)
    ti.size = len(data)
    ti.mode = mode
    ti.mtime = 0
    tf.addfile(ti, io.BytesIO(data))


def _collect_state_entries(state_dir):
    entries = []
    if not state_dir:
        return entries
    sp = Path(state_dir)
    if not sp.is_dir():
        return entries
    for dirpath, dirnames, filenames in os.walk(sp, followlinks=False):
        dirnames[:] = sorted(d for d in dirnames if d not in ("__pycache__", "worktrees"))
        for fn in sorted(filenames):
            fp = Path(dirpath) / fn
            if fp.is_symlink() or not fp.is_file():
                continue
            if fp.stat().st_size > _max_file_bytes():
                continue
            rel = fp.relative_to(sp).as_posix()
            entries.append((rel, fp.read_bytes()))
    return entries


def pack_workspace(root, out_bundle_path, workspace_id="", workspace_name="", state_dir=None, active_agent_id="root"):
    root_p, git_info, candidates = _collect_workspace_files(root)
    max_file = _max_file_bytes()
    max_bundle = _max_bundle_bytes()

    files_meta = []
    skipped = []
    base_hashes = {}
    total_bytes = 0
    file_blobs = []

    for rel in candidates:
        fp = root_p / rel
        st = fp.stat()
        if st.st_size > max_file:
            skipped.append({"path": rel, "reason": "exceeds_max_file_bytes", "size": st.st_size})
            continue
        if total_bytes + st.st_size > max_bundle:
            skipped.append({"path": rel, "reason": "exceeds_max_bundle_bytes", "size": st.st_size})
            continue
        data = fp.read_bytes()
        sha = _sha256_bytes(data)
        total_bytes += len(data)
        base_hashes[rel] = sha
        files_meta.append({
            "path": rel,
            "action": "upsert",
            "sha256": sha,
            "mode": st.st_mode & 0o777,
            "size": len(data),
            "is_binary": _is_binary_bytes(data),
        })
        file_blobs.append((rel, data, st.st_mode & 0o777))

    state_entries = _collect_state_entries(state_dir)
    manifest = {
        "schema_version": 1,
        "bundle_id": str(uuid.uuid4()),
        "direction": "pc_to_server",
        "created_at": datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "device_name": socket.gethostname(),
        "repo_mode": "git" if git_info is not None else "plain",
        "git": {
            "remote_url": git_info["remote_url"],
            "branch": git_info["branch"],
            "head_sha": git_info["head_sha"],
            "had_staged": git_info["had_staged"],
            "had_unstaged": git_info["had_unstaged"],
            "staged_patch_sha256": git_info["staged_patch_sha256"],
            "unstaged_patch_sha256": git_info["unstaged_patch_sha256"],
        } if git_info is not None else None,
        "workspace_state": {
            "workspace_id": str(workspace_id or ""),
            "workspace_name": str(workspace_name or root_p.name),
            "relative_cwd": ".",
            "active_agent_id": str(active_agent_id or "root"),
            "included_state_files": [rel for rel, _ in state_entries],
        },
        "files": files_meta,
        "skipped_files": skipped,
        "base_snapshot_hashes": base_hashes,
    }

    out_p = Path(out_bundle_path)
    out_p.parent.mkdir(parents=True, exist_ok=True)
    with tarfile.open(out_p, "w:gz") as tf:
        _add_bytes_to_tar(tf, "manifest.json", json.dumps(manifest, indent=2).encode("utf-8"))
        for rel, data, mode in file_blobs:
            _add_bytes_to_tar(tf, f"files/{rel}", data, mode=mode)
        if git_info is not None:
            if git_info["staged_bytes"]:
                _add_bytes_to_tar(tf, "patches/staged.patch", git_info["staged_bytes"])
            if git_info["unstaged_bytes"]:
                _add_bytes_to_tar(tf, "patches/unstaged.patch", git_info["unstaged_bytes"])
        for rel, data in state_entries:
            _add_bytes_to_tar(tf, f"swades_state/{rel}", data)

    return manifest, _sha256_file(out_p)


def compute_server_delta(repo_root, base_snapshot_hashes):
    repo_p = Path(repo_root).resolve()
    ignore_pats = _load_swadesignore(repo_p)
    current = {}
    for dirpath, dirnames, filenames in os.walk(repo_p, followlinks=False):
        dirnames[:] = sorted(
            d for d in dirnames
            if d not in HARD_EXCLUDED_DIRS and not _is_ignored(
                Path(dirpath, d).relative_to(repo_p).as_posix(), ignore_pats
            )
        )
        for fn in sorted(filenames):
            fp = Path(dirpath) / fn
            if fp.is_symlink() or not fp.is_file():
                continue
            rel = fp.relative_to(repo_p).as_posix()
            if _is_ignored(rel, ignore_pats):
                continue
            data = fp.read_bytes()
            current[rel] = (data, _sha256_bytes(data), fp.stat().st_mode & 0o777)

    base = dict(base_snapshot_hashes or {})
    added = []
    modified = []
    deleted = []
    for rel in sorted(current.keys()):
        _, sha, _ = current[rel]
        if rel not in base:
            added.append(rel)
        elif base[rel] != sha:
            modified.append(rel)
    for rel in sorted(base.keys()):
        if rel not in current:
            deleted.append(rel)
    return current, added, modified, deleted


def pack_delta_bundle(repo_root, base_snapshot_hashes, out_bundle_path, workspace_id="", workspace_name="", state_dir=None, base_blobs=None):
    current, added, modified, deleted = compute_server_delta(repo_root, base_snapshot_hashes)
    changed_paths = added + modified
    files_meta = []
    diff_chunks = []

    for rel in changed_paths:
        data, sha, mode = current[rel]
        is_bin = _is_binary_bytes(data)
        files_meta.append({
            "path": rel,
            "action": "upsert",
            "sha256": sha,
            "mode": mode,
            "size": len(data),
            "is_binary": is_bin,
        })
        if not is_bin:
            old_text = ""
            if base_blobs and rel in base_blobs:
                old_text = base_blobs[rel].decode("utf-8", "replace")
            new_text = data.decode("utf-8", "replace")
            ud = list(difflib.unified_diff(
                old_text.splitlines(True),
                new_text.splitlines(True),
                fromfile=f"a/{rel}",
                tofile=f"b/{rel}",
            ))
            if ud:
                diff_chunks.append("".join(ud))

    for rel in deleted:
        files_meta.append({
            "path": rel,
            "action": "delete",
            "sha256": None,
            "mode": 0,
            "size": 0,
            "is_binary": False,
        })

    state_entries = _collect_state_entries(state_dir)
    manifest = {
        "schema_version": 1,
        "bundle_id": str(uuid.uuid4()),
        "direction": "server_to_pc",
        "created_at": datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "device_name": socket.gethostname(),
        "repo_mode": "plain",
        "git": None,
        "workspace_state": {
            "workspace_id": str(workspace_id or ""),
            "workspace_name": str(workspace_name or ""),
            "relative_cwd": ".",
            "active_agent_id": "root",
            "included_state_files": [rel for rel, _ in state_entries],
        },
        "files": files_meta,
        "skipped_files": [],
        "base_snapshot_hashes": dict(base_snapshot_hashes or {}),
    }

    out_p = Path(out_bundle_path)
    out_p.parent.mkdir(parents=True, exist_ok=True)
    with tarfile.open(out_p, "w:gz") as tf:
        _add_bytes_to_tar(tf, "manifest.json", json.dumps(manifest, indent=2).encode("utf-8"))
        for rel in changed_paths:
            data, _, mode = current[rel]
            _add_bytes_to_tar(tf, f"files/{rel}", data, mode=mode)
        if diff_chunks:
            _add_bytes_to_tar(tf, "patches/remote_changes.diff", "".join(diff_chunks).encode("utf-8"))
        for rel, data in state_entries:
            _add_bytes_to_tar(tf, f"swades_state/{rel}", data)

    return manifest, _sha256_file(out_p), "".join(diff_chunks)


def _validate_rel_member(name):
    raw = str(name or "").replace("\\", "/")
    if not raw or raw.startswith("/") or re.match(r"^[A-Za-z]:", raw):
        raise SecurityError(f"unsafe absolute or drive path in bundle: {name}")
    parts = [p for p in raw.split("/") if p and p != "."]
    if not parts or ".." in parts:
        raise SecurityError(f"path traversal in bundle: {name}")
    return "/".join(parts)


def _safe_target(dest_real, rel):
    target = os.path.realpath(os.path.join(dest_real, rel))
    if target != dest_real and not target.startswith(dest_real + os.sep):
        raise SecurityError(f"extracted path escapes destination: {rel}")
    return target


def unpack_to_sandbox(bundle_path, dest_root, state_dest=None):
    dest_p = Path(dest_root)
    dest_p.mkdir(parents=True, exist_ok=True)
    dest_real = os.path.realpath(dest_p)
    state_real = os.path.realpath(state_dest) if state_dest else None
    if state_dest:
        Path(state_dest).mkdir(parents=True, exist_ok=True)

    manifest = None
    extracted_hashes = {}

    with tarfile.open(bundle_path, "r:gz") as tf:
        members = tf.getmembers()
        for m in members:
            if m.issym() or m.islnk() or m.ischr() or m.isblk() or m.isfifo():
                raise SecurityError(f"disallowed special tar member: {m.name}")
            clean = _validate_rel_member(m.name)
            if m.isdir():
                continue
            if not m.isreg():
                raise SecurityError(f"unsupported tar member type: {m.name}")
            fobj = tf.extractfile(m)
            if fobj is None:
                continue
            data = fobj.read()
            if clean == "manifest.json":
                manifest = json.loads(data.decode("utf-8"))
            elif clean.startswith("files/"):
                rel = clean[len("files/"):]
                rel_clean = _validate_rel_member(rel)
                target = _safe_target(dest_real, rel_clean)
                os.makedirs(os.path.dirname(target), exist_ok=True)
                with open(target, "wb") as out_f:
                    out_f.write(data)
                if m.mode:
                    try:
                        os.chmod(target, m.mode & 0o777)
                    except OSError:
                        pass
                extracted_hashes[rel_clean] = _sha256_bytes(data)
            elif clean.startswith("swades_state/") and state_real:
                rel = clean[len("swades_state/"):]
                rel_clean = _validate_rel_member(rel)
                target = _safe_target(state_real, rel_clean)
                os.makedirs(os.path.dirname(target), exist_ok=True)
                with open(target, "wb") as out_f:
                    out_f.write(data)

    if not isinstance(manifest, dict):
        raise PackError("missing manifest.json in bundle")

    for entry in manifest.get("files") or []:
        if entry.get("action") == "upsert":
            p = entry.get("path")
            if extracted_hashes.get(p) != entry.get("sha256"):
                raise PackError(f"SHA-256 verification failed for {p}")

    return manifest


def _ensure_git_exclude(local_dir, pattern):
    excl = Path(local_dir) / ".git" / "info" / "exclude"
    if excl.parent.is_dir():
        cur = excl.read_text(encoding="utf-8", errors="replace") if excl.is_file() else ""
        if pattern not in cur.splitlines():
            with open(excl, "a", encoding="utf-8") as f:
                if cur and not cur.endswith("\n"):
                    f.write("\n")
                f.write(pattern + "\n")


def apply_pull_to_pc(local_dir, pull_bundle_path, strategy="safe", local_state_dir=None, handoff_id="handoff"):
    local_p = Path(local_dir).resolve()
    local_real = os.path.realpath(local_p)
    bundle_sha = _sha256_file(pull_bundle_path)

    with tempfile.TemporaryDirectory() as tmp:
        stage_repo = Path(tmp) / "repo"
        stage_state = Path(tmp) / "state"
        manifest = unpack_to_sandbox(pull_bundle_path, stage_repo, state_dest=stage_state)

        base_hashes = manifest.get("base_snapshot_hashes") or {}
        entries = manifest.get("files") or []
        conflicts = []
        applied = []
        deleted = []
        backup_dir = local_p / ".swades_backup" / str(handoff_id or manifest.get("bundle_id") or "latest")

        if strategy == "branch" and (local_p / ".git").exists():
            short = re.sub(r"[^a-zA-Z0-9_-]", "", str(handoff_id or manifest.get("bundle_id") or "sync"))[:12]
            br = f"swades/handoff-{short}"
            chk = _git_run(local_p, ["checkout", "-B", br])
            if chk.returncode != 0:
                raise PackError(f"git checkout failed: {chk.stderr.strip()}")

        for entry in entries:
            rel = _validate_rel_member(entry["path"])
            target = Path(_safe_target(local_real, rel))
            action = entry.get("action")
            base_sha = base_hashes.get(rel)
            cur_sha = _sha256_file(target) if target.is_file() else None

            is_conflict = False
            if strategy == "safe":
                if action == "upsert":
                    if cur_sha is not None and cur_sha != entry.get("sha256") and cur_sha != base_sha:
                        is_conflict = True
                elif action == "delete":
                    if cur_sha is not None and cur_sha != base_sha:
                        is_conflict = True

            if cur_sha is not None and (is_conflict or strategy == "force"):
                b_dst = backup_dir / rel
                b_dst.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(target, b_dst)
                _ensure_git_exclude(local_p, ".swades_backup/")

            if is_conflict:
                conflicts.append(rel)
                if action == "upsert":
                    src = stage_repo / rel
                    remote_copy = target.with_name(target.name + ".swades-remote")
                    remote_copy.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copy2(src, remote_copy)
                continue

            if action == "upsert":
                src = stage_repo / rel
                target.parent.mkdir(parents=True, exist_ok=True)
                fd, tmp_name = tempfile.mkstemp(dir=str(target.parent), prefix=".swades_tmp_")
                try:
                    with os.fdopen(fd, "wb") as tf_out:
                        tf_out.write(src.read_bytes())
                    os.replace(tmp_name, target)
                    if entry.get("mode"):
                        try:
                            os.chmod(target, int(entry["mode"]) & 0o777)
                        except OSError:
                            pass
                except Exception:
                    if os.path.exists(tmp_name):
                        os.unlink(tmp_name)
                    raise
                applied.append(rel)
            elif action == "delete":
                if target.is_file():
                    target.unlink()
                    deleted.append(rel)

        if local_state_dir and stage_state.is_dir():
            ls_p = Path(local_state_dir).resolve()
            ls_p.mkdir(parents=True, exist_ok=True)
            for dp, _, fns in os.walk(stage_state):
                for fn in fns:
                    sp = Path(dp) / fn
                    rel_s = sp.relative_to(stage_state).as_posix()
                    dst = Path(_safe_target(os.path.realpath(ls_p), rel_s))
                    dst.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copy2(sp, dst)

    return {
        "applied": applied,
        "deleted": deleted,
        "conflicts": conflicts,
        "backup_dir": str(backup_dir) if backup_dir.exists() else "",
        "bundle_sha256": bundle_sha,
        "verified": True,
    }
