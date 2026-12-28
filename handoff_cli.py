"""Swades PC CLI for ephemeral workspace handoff (login, push, status, pull, attach, abort)."""

import argparse
import hashlib
import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
import webbrowser
from pathlib import Path

from engine.handoff_pack import apply_pull_to_pc, pack_workspace


def remote_config_path():
    custom = os.environ.get("SWADES_REMOTE_CONFIG")
    return Path(custom) if custom else (Path.home() / ".swades" / "remote.json")


def load_remote_config():
    p = remote_config_path()
    if not p.is_file():
        return None
    try:
        return json.loads(p.read_text(encoding="utf-8"))
    except Exception:
        return None


def save_remote_config(data):
    p = remote_config_path()
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(data, indent=2), encoding="utf-8")
    if os.name == "posix":
        os.chmod(p, 0o600)


def _handoff_state_path(directory="."):
    return Path(directory).resolve() / ".swades_handoff.json"


def load_handoff_state(directory="."):
    p = _handoff_state_path(directory)
    if not p.is_file():
        return None
    try:
        return json.loads(p.read_text(encoding="utf-8"))
    except Exception:
        return None


def save_handoff_state(directory, data):
    root = Path(directory).resolve()
    p = root / ".swades_handoff.json"
    p.write_text(json.dumps(data, indent=2), encoding="utf-8")
    excl = root / ".git" / "info" / "exclude"
    if excl.parent.is_dir():
        cur = excl.read_text(encoding="utf-8", errors="replace") if excl.is_file() else ""
        if ".swades_handoff.json" not in cur.splitlines():
            with open(excl, "a", encoding="utf-8") as f:
                if cur and not cur.endswith("\n"):
                    f.write("\n")
                f.write(".swades_handoff.json\n")


def _http_json(url, method="GET", token="", body=None, headers=None, timeout=20):
    hdrs = {"Accept": "application/json", "User-Agent": "Mozilla/5.0 (X11; Linux x86_64) SwadesCLI/1.0", **(headers or {})}
    if token:
        hdrs["Authorization"] = f"Bearer {token}"
    raw = None
    if body is not None:
        hdrs.setdefault("Content-Type", "application/json")
        raw = json.dumps(body).encode("utf-8")
    req = urllib.request.Request(url, data=raw, headers=hdrs, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8") or "{}")
    except urllib.error.HTTPError as exc:
        msg = exc.read().decode("utf-8", "replace")
        try:
            err = json.loads(msg)
            msg = (err.get("error") or {}).get("message") or msg
        except Exception:
            pass
        raise RuntimeError(f"HTTP {exc.code}: {msg}")


def _require_remote():
    cfg = load_remote_config()
    if not cfg or not cfg.get("server_url") or not cfg.get("token"):
        raise RuntimeError("Not paired with a remote Swades server. Run `/login --server <URL>` or `python3 handoff_cli.py login --server <URL>` first.")
    return cfg


def default_server_url():
    env_url = (os.environ.get("SWADES_DEFAULT_SERVER") or "").strip().rstrip("/")
    if env_url:
        return env_url
    try:
        with urllib.request.urlopen("http://127.0.0.1:6081/v1/health", timeout=0.25) as r:
            if r.status == 200:
                return "http://127.0.0.1:6081"
    except Exception:
        pass
    return "https://phone-whisper-server.pages.dev/swades"


def cmd_login(server_url=None, token=None):
    base = str(server_url or "").strip().rstrip("/")
    if not base and not token:
        existing = load_remote_config()
        if existing and existing.get("token"):
            print(f"✓ Already paired as @{existing.get('username', 'user')} on {existing.get('server_url')}")
            try:
                ans = input("Re-pair? [y/N]: ").strip().lower()
            except (EOFError, KeyboardInterrupt):
                print()
                return 0
            if ans not in ("y", "yes"):
                return 0
    if not base:
        d_url = default_server_url()
        try:
            entered = input(f"Server URL [Enter for default: {d_url}]: ").strip().rstrip("/")
        except (EOFError, KeyboardInterrupt):
            print()
            return 1
        base = entered or d_url
    dev = socket.gethostname()
    if token:
        _, me = _http_json(f"{base}/v1/auth/me", token=token.strip())
        save_remote_config({"server_url": base, "token": token.strip(), "username": me.get("username", "owner"), "device_name": dev})
        print(f"✓ Connected as @{me.get('username', 'owner')} — run /handoff push anytime.")
        return 0

    _, start = _http_json(f"{base}/v1/auth/device/start", method="POST", body={"device_name": dev})
    verify_url = f"{base}/?device_code={urllib.parse.quote(start['user_code'])}"
    box_lines = [
        "Swades Device Pairing",
        f"URL:  {verify_url}",
        f"Code: {start['user_code']}",
    ]
    bw = max(len(ln) for ln in box_lines)
    print(f"+{'-' * (bw + 2)}+")
    for ln in box_lines:
        print(f"| {ln:<{bw}} |")
    print(f"+{'-' * (bw + 2)}+")
    try:
        if sys.platform.startswith("linux") and shutil.which("xdg-open"):
            subprocess.Popen(["xdg-open", verify_url], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)
        else:
            webbrowser.open(verify_url)
    except Exception:
        pass
    interval = max(1, int(start.get("interval") or 3))
    deadline = time.time() + int(start.get("expires_in") or 600)
    frames = "⠋⠙⠹⠸⠼⠴⠦⠧⠇⠏"
    idx = 0
    while time.time() < deadline:
        sys.stdout.write(f"\r{frames[idx % len(frames)]} Waiting for approval...")
        sys.stdout.flush()
        idx += 1
        time.sleep(interval)
        _, poll = _http_json(f"{base}/v1/auth/device/poll", method="POST", body={"device_code": start["device_code"]})
        if poll.get("status") == "approved" and poll.get("token"):
            sys.stdout.write("\r" + " " * 32 + "\r")
            sys.stdout.flush()
            uname = poll.get("username", poll.get("user_id", "user"))
            save_remote_config({
                "server_url": base,
                "token": poll["token"],
                "username": uname,
                "device_name": dev,
            })
            print(f"✓ Connected as @{uname} — run /handoff push anytime.")
            return 0
    sys.stdout.write("\r" + " " * 32 + "\r")
    raise RuntimeError("Device login timed out")


def cmd_push(directory=".", name="", state_dir=None):
    rem = _require_remote()
    root = Path(directory).resolve()
    existing = load_handoff_state(root)
    eff_state = state_dir or os.environ.get("AGENT_HOME") or str(Path.home() / ".react-agent")
    with tempfile.NamedTemporaryFile(suffix=".tar.gz", delete=False) as tf:
        tmp_tar = tf.name
    try:
        manifest, tar_sha = pack_workspace(root, tmp_tar, workspace_name=name or root.name, state_dir=eff_state if os.path.isdir(eff_state) else None)
        raw = Path(tmp_tar).read_bytes()
    finally:
        if os.path.exists(tmp_tar):
            os.unlink(tmp_tar)

    hdrs = {
        "Content-Type": "application/gzip",
        "User-Agent": "Mozilla/5.0 (X11; Linux x86_64) SwadesCLI/1.0",
        "Authorization": f"Bearer {rem['token']}",
        "X-Swades-Manifest-SHA256": tar_sha,
        "X-Swades-Device": rem.get("device_name") or socket.gethostname(),
        "X-Swades-Workspace-Name": name or root.name,
    }
    if existing and existing.get("handoff_id") and existing.get("server_url") == rem["server_url"]:
        hdrs["X-Swades-Handoff-Id"] = existing["handoff_id"]

    req = urllib.request.Request(f"{rem['server_url'].rstrip('/')}/v1/handoffs/push", data=raw, headers=hdrs, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=60) as resp:
            res = json.loads(resp.read().decode("utf-8") or "{}")
    except urllib.error.HTTPError as exc:
        raise RuntimeError(f"Push failed HTTP {exc.code}: {exc.read().decode('utf-8', 'replace')}")

    save_handoff_state(root, {
        "handoff_id": res["handoff_id"],
        "workspace_id": res["workspace_id"],
        "server_url": rem["server_url"],
        "pushed_at": manifest["created_at"],
        "base_head_sha": (manifest.get("git") or {}).get("head_sha"),
    })
    web_url = f"{rem['server_url'].rstrip('/')}/?workspace={res['workspace_id']}"
    print(f"✓ Handoff pushed: {res['handoff_id']} ({res.get('files_count', 0)} files, {len(raw) / 1024:.1f} KB)")
    if res.get("skipped_files"):
        print(f"  ! Skipped {len(res['skipped_files'])} oversized file(s)")
    print(f"  Open: {web_url}")
    print("  → Back on PC: /handoff pull")
    return res


def cmd_status(directory="."):
    rem = _require_remote()
    st = load_handoff_state(directory)
    if not st or not st.get("handoff_id"):
        print(f"No active handoff in this directory. Run `/handoff push` to sync to @{rem.get('username', 'server')}.")
        return None
    _, res = _http_json(f"{rem['server_url'].rstrip('/')}/v1/handoffs/{urllib.parse.quote(st['handoff_id'])}/status", token=rem["token"])
    print(f"Handoff {res['handoff_id']} [{res['status']}] | active_runs={res.get('active_runs', 0)}")
    print(f"  added={len(res.get('added', []))} modified={len(res.get('modified', []))} deleted={len(res.get('deleted', []))}")
    return res


def cmd_list():
    rem = _require_remote()
    base = rem["server_url"].rstrip("/")
    _, res = _http_json(f"{base}/v1/handoffs/workspaces", token=rem["token"])
    wss = res.get("workspaces") or []
    if not wss:
        print("No workspaces on remote server.")
        return []
    for w in wss:
        tag = "handoff" if w.get("handoff_id") else "phone"
        print(f"  {w['workspace_id']}  [{tag}]  {w.get('name', w['workspace_id'])}")
    print("  → /handoff pull <id>")
    return wss


def cmd_pull(directory=".", strategy="safe", keep_remote=False, ack_wipe_on_conflict=False, workspace_id=None):
    rem = _require_remote()
    root = Path(directory).resolve()
    base = rem["server_url"].rstrip("/")
    if workspace_id:
        _, prom = _http_json(f"{base}/v1/handoffs/from-workspace", method="POST", token=rem["token"], body={"workspace_id": str(workspace_id).strip()})
        hid = prom["handoff_id"]
    else:
        st = load_handoff_state(root)
        if not st or not st.get("handoff_id"):
            raise RuntimeError("No handoff here. → /handoff push  or  /handoff list")
        hid = st["handoff_id"]

    req = urllib.request.Request(
        f"{base}/v1/handoffs/{urllib.parse.quote(hid)}/pull?include_state=1",
        headers={"Authorization": f"Bearer {rem['token']}", "User-Agent": "Mozilla/5.0 (X11; Linux x86_64) SwadesCLI/1.0"},
    )
    try:
        with urllib.request.urlopen(req, timeout=60) as resp:
            bundle_sha = (resp.headers.get("X-Swades-Bundle-SHA256") or "").strip().lower()
            raw = resp.read()
    except urllib.error.HTTPError as exc:
        raise RuntimeError(f"Pull failed HTTP {exc.code}: {exc.read().decode('utf-8', 'replace')}")

    if bundle_sha and hashlib.sha256(raw).hexdigest() != bundle_sha:
        raise RuntimeError("Downloaded bundle SHA-256 verification failed; server copy preserved.")

    with tempfile.NamedTemporaryFile(suffix=".tar.gz", delete=False) as tf:
        tf.write(raw)
        tmp_tar = tf.name
    try:
        res = apply_pull_to_pc(root, tmp_tar, strategy=strategy, handoff_id=hid)
    finally:
        if os.path.exists(tmp_tar):
            os.unlink(tmp_tar)

    print(f"✓ Applied {len(res['applied'])} file(s), deleted {len(res['deleted'])}, conflicts {len(res['conflicts'])}")
    if res["conflicts"]:
        print(f"  ! Conflict: {', '.join(res['conflicts'])} (remote saved as *.swades-remote)")
        if workspace_id:
            save_handoff_state(root, {"handoff_id": hid, "workspace_id": str(workspace_id).strip(), "server_url": rem["server_url"]})
    if not keep_remote and res["verified"] and (not res["conflicts"] or ack_wipe_on_conflict):
        _, ack = _http_json(
            f"{base}/v1/handoffs/{urllib.parse.quote(hid)}/ack-wipe",
            method="POST",
            token=rem["token"],
            body={"bundle_sha256": res["bundle_sha256"]},
        )
        freed_mb = (ack.get("freed_bytes") or 0) / (1024 * 1024)
        print(f"✓ Synced locally and permanently wiped ephemeral workspace from server (freed {freed_mb:.2f} MB).")
        hp = _handoff_state_path(root)
        if hp.is_file():
            hp.unlink()
    elif res["conflicts"] and not keep_remote and not ack_wipe_on_conflict:
        print("  → Resolve: /handoff resolve  (or /handoff abort)")
    return res


def cmd_resolve(directory=".", choice=None):
    root = Path(directory).resolve()
    conflicts = sorted(
        p for p in root.rglob("*.swades-remote")
        if p.is_file() and ".git" not in p.parts and ".swades_backup" not in p.parts
    )
    if not conflicts:
        print("No conflicts to resolve.")
        return {"resolved": 0, "remaining": 0}
    norm = (choice or "").strip().lower()
    if norm in ("remote", "keep-remote", "2"):
        norm = "keep-remote"
    elif norm in ("local", "keep-local", "1"):
        norm = "keep-local"
    elif norm:
        raise RuntimeError("Use `keep-local` or `keep-remote`.")
    resolved = 0
    for rc in conflicts:
        orig = rc.with_name(rc.name[: -len(".swades-remote")])
        rel = orig.relative_to(root)
        pick = norm
        if not pick:
            ans = input(f"  {rel}: [1] Keep local  [2] Use remote  [3] Skip: ").strip()
            pick = {"1": "keep-local", "2": "keep-remote"}.get(ans, "skip")
        if pick == "keep-remote":
            os.replace(rc, orig)
            print(f"  ✓ Used remote: {rel}")
            resolved += 1
        elif pick == "keep-local":
            rc.unlink()
            print(f"  ✓ Kept local: {rel}")
            resolved += 1
    remaining = len(conflicts) - resolved
    if remaining == 0:
        st = load_handoff_state(root)
        if st and st.get("handoff_id"):
            try:
                cmd_abort(root)
            except Exception:
                pass
    return {"resolved": resolved, "remaining": remaining}


def cmd_abort(directory="."):
    rem = _require_remote()
    root = Path(directory).resolve()
    st = load_handoff_state(root)
    if not st or not st.get("handoff_id"):
        raise RuntimeError("No active handoff bound to this directory.")
    _, res = _http_json(f"{rem['server_url'].rstrip('/')}/v1/handoffs/{urllib.parse.quote(st['handoff_id'])}?force=1", method="DELETE", token=rem["token"])
    hp = _handoff_state_path(root)
    if hp.is_file():
        hp.unlink()
    print(f"✓ Aborted and wiped remote handoff {st['handoff_id']}")
    return res


def cmd_attach(directory="."):
    rem = _require_remote()
    st = load_handoff_state(directory)
    if not st or not st.get("workspace_id"):
        raise RuntimeError("No active handoff bound to this directory.")
    base = rem["server_url"].rstrip("/")
    wid = st["workspace_id"]
    print(f"Attached to remote workspace {wid} at {base} (Ctrl+C to detach)")
    while True:
        try:
            prompt_txt = input("remote> ").strip()
        except (EOFError, KeyboardInterrupt):
            print()
            break
        if not prompt_txt:
            continue
        if prompt_txt in ("/exit", "/quit", "exit"):
            break
        _, run = _http_json(f"{base}/v1/workspaces/{urllib.parse.quote(wid)}/runs", method="POST", token=rem["token"], body={"prompt": prompt_txt})
        rid = run["id"]
        while True:
            time.sleep(1.0)
            _, r = _http_json(f"{base}/v1/runs/{urllib.parse.quote(rid)}", token=rem["token"])
            if r.get("status") != "running":
                print(r.get("result") or f"[{r.get('status')}]")
                break
    return 0


def main(argv=None):
    ap = argparse.ArgumentParser(prog="swades-handoff")
    sub = ap.add_subparsers(dest="cmd")

    p_login = sub.add_parser("login")
    p_login.add_argument("--server", default="")
    p_login.add_argument("--token", default="")

    p_hf = sub.add_parser("handoff")
    hf_sub = p_hf.add_subparsers(dest="action")

    p_push = hf_sub.add_parser("push")
    p_push.add_argument("--dir", default=".")
    p_push.add_argument("--name", default="")

    p_st = hf_sub.add_parser("status")
    p_st.add_argument("--dir", default=".")

    hf_sub.add_parser("list")

    p_pull = hf_sub.add_parser("pull")
    p_pull.add_argument("--dir", default=".")
    p_pull.add_argument("--workspace", default="")
    p_pull.add_argument("--strategy", default="safe", choices=("safe", "branch", "force"))
    p_pull.add_argument("--keep-remote", action="store_true")
    p_pull.add_argument("--ack-wipe-on-conflict", action="store_true")

    p_att = hf_sub.add_parser("attach")
    p_att.add_argument("--dir", default=".")

    p_ab = hf_sub.add_parser("abort")
    p_ab.add_argument("--dir", default=".")
    p_res = hf_sub.add_parser("resolve")
    p_res.add_argument("--dir", default=".")
    p_res.add_argument("--choice", default="", choices=["", "keep-local", "keep-remote"])

    ns = ap.parse_args(argv)
    if ns.cmd == "login":
        return cmd_login(ns.server or None, ns.token or None)
    if ns.cmd == "handoff":
        if ns.action == "push":
            cmd_push(ns.dir, ns.name)
            return 0
        if ns.action == "status":
            cmd_status(ns.dir)
            return 0
        if ns.action == "list":
            cmd_list()
            return 0
        if ns.action == "pull":
            cmd_pull(ns.dir, strategy=ns.strategy, keep_remote=ns.keep_remote, ack_wipe_on_conflict=ns.ack_wipe_on_conflict, workspace_id=ns.workspace or None)
            return 0
        if ns.action == "attach":
            return cmd_attach(ns.dir)
        if ns.action == "abort":
            cmd_abort(ns.dir)
        if ns.action == "resolve":
            cmd_resolve(ns.dir, choice=ns.choice or None)
            return 0
    ap.print_help()
    return 1


if __name__ == "__main__":
    sys.exit(main())
