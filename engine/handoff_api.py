"""HTTP/SSE control plane for Swades Ephemeral Workspace Handoffs and Device Auth."""

import hashlib
import json
import os
import re
import tempfile
import threading
import time
import urllib.parse
import uuid
from pathlib import Path

from engine.auth import AuthError
from engine.handoff_auth import HandoffAuthStore
from engine.handoff_pack import PackError, compute_server_delta, pack_delta_bundle, unpack_to_sandbox
from engine.handoff_sandbox import HandoffSandboxManager, QuotaExceededError, _dir_size_bytes
from engine.workspaces import WorkspaceError


class HandoffAPI:
    def __init__(self, workspaces, runner):
        self.workspaces = workspaces
        self.runner = runner
        self.auth = HandoffAuthStore(workspaces.engine_home / "handoff_auth.db")
        self.sandbox = HandoffSandboxManager(workspaces.engine_home)
        self.sandbox.start_reaper()
        self._ev_lock = threading.Lock()
        self._ev_cond = threading.Condition(self._ev_lock)
        self._events = []
        self._ev_seq = 0

    def _emit(self, ev_type, data):
        with self._ev_cond:
            self._ev_seq += 1
            self._events.append({"id": self._ev_seq, "type": ev_type, "data": data, "ts": time.time()})
            if len(self._events) > 200:
                self._events = self._events[-200:]
            self._ev_cond.notify_all()

    def _cors(self, handler):
        origins = [x.strip() for x in os.environ.get("SWADES_CORS_ORIGINS", "").split(",") if x.strip()]
        if not origins:
            return
        req_o = handler.headers.get("Origin", "")
        if "*" in origins:
            handler.send_header("Access-Control-Allow-Origin", "*")
        elif req_o in origins:
            handler.send_header("Access-Control-Allow-Origin", req_o)
            handler.send_header("Vary", "Origin")
        handler.send_header("Access-Control-Allow-Headers", "Authorization, Content-Type, X-Swades-Manifest-SHA256, X-Swades-Device, X-Swades-Workspace-Name, X-Swades-Handoff-Id, Last-Event-ID")
        handler.send_header("Access-Control-Allow-Methods", "GET, POST, DELETE, OPTIONS")

    def _json(self, handler, status, payload):
        raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        handler.send_response(status)
        handler.send_header("Content-Type", "application/json")
        handler.send_header("Content-Length", str(len(raw)))
        self._cors(handler)
        handler.end_headers()
        handler.wfile.write(raw)

    def _err(self, handler, status, code, msg):
        self._json(handler, status, {"error": {"code": code, "message": msg}})

    def _read_bytes(self, handler, max_bytes=120 * 1024 * 1024):
        try:
            length = int(handler.headers.get("Content-Length") or "0")
        except ValueError:
            raise PackError("invalid Content-Length")
        if length < 0 or length > max_bytes:
            raise QuotaExceededError("payload exceeds max upload size", 507)
        return handler.rfile.read(length) if length else b""

    def _read_json(self, handler):
        raw = self._read_bytes(handler, max_bytes=1024 * 1024)
        if not raw:
            return {}
        return json.loads(raw.decode("utf-8"))

    def _public_base(self, handler):
        proto = handler.headers.get("X-Forwarded-Proto") or "http"
        host = handler.headers.get("X-Forwarded-Host") or handler.headers.get("Host") or "127.0.0.1:6081"
        return f"{proto}://{host}"

    def _require_owner(self, handler, hid):
        caller = self.auth.authenticate_headers(handler.headers)
        rec = self.auth.get_handoff_owner(hid, caller["user_id"])
        if not rec:
            raise AuthError("not_found", f"handoff {hid} not found", 404)
        meta = self.sandbox.read_meta(hid)
        if not meta:
            raise AuthError("not_found", f"handoff {hid} not found", 404)
        return caller, rec, meta

    def handle(self, handler, method, raw_path):
        parsed = urllib.parse.urlsplit(raw_path)
        path = parsed.path
        qs = urllib.parse.parse_qs(parsed.query)

        if not (path.startswith("/v1/auth/") or path == "/v1/handoffs" or path.startswith("/v1/handoffs/")):
            return False

        try:
            if method == "OPTIONS":
                handler.send_response(204)
                self._cors(handler)
                handler.end_headers()
                return True

            if path == "/v1/auth/device/start" and method == "POST":
                d = self._read_json(handler)
                res = self.auth.start_device_flow(device_name=d.get("device_name", "PC"), base_url=self._public_base(handler))
                self._json(handler, 200, res)
                return True

            if path == "/v1/auth/device/approve" and method == "POST":
                caller = self.auth.authenticate_headers(handler.headers)
                d = self._read_json(handler)
                res = self.auth.approve_device_code(d.get("user_code", ""), caller["user_id"], username=caller.get("username"))
                self._json(handler, 200, res)
                return True

            if path == "/v1/auth/device/poll" and method == "POST":
                d = self._read_json(handler)
                res = self.auth.poll_device_code(d.get("device_code", ""))
                self._json(handler, 200, res)
                return True

            if path == "/v1/auth/me" and method == "GET":
                caller = self.auth.authenticate_headers(handler.headers)
                self._json(handler, 200, caller)
                return True

            if path == "/v1/auth/logout" and method == "POST":
                self._json(handler, 200, self.auth.revoke_bearer(handler.headers))
                return True

            if path == "/v1/handoffs/push" and method == "POST":
                caller = self.auth.authenticate_headers(handler.headers)
                raw_tar = self._read_bytes(handler)
                expected_sha = (handler.headers.get("X-Swades-Manifest-SHA256") or "").strip().lower()
                if expected_sha and hashlib.sha256(raw_tar).hexdigest() != expected_sha:
                    self._err(handler, 400, "sha256_mismatch", "bundle SHA-256 mismatch")
                    return True
                self.sandbox.check_quotas(len(raw_tar) * 4)

                hid = (handler.headers.get("X-Swades-Handoff-Id") or "").strip() or f"hf_{uuid.uuid4().hex[:12]}"
                if not re.fullmatch(r"[A-Za-z0-9_-]{4,64}", hid):
                    self._err(handler, 400, "invalid_handoff_id", "invalid handoff_id")
                    return True
                dev_name = (handler.headers.get("X-Swades-Device") or caller.get("device_name") or "PC")[:64]
                ws_name = (handler.headers.get("X-Swades-Workspace-Name") or "").strip()

                repo_dir = self.sandbox.repo_dir(hid)
                state_dir = self.sandbox.state_dir(hid)
                with tempfile.NamedTemporaryFile(suffix=".tar.gz", delete=False) as tf:
                    tf.write(raw_tar)
                    tmp_tar = tf.name
                try:
                    manifest = unpack_to_sandbox(tmp_tar, repo_dir, state_dest=state_dir)
                finally:
                    if os.path.exists(tmp_tar):
                        os.unlink(tmp_tar)

                size_bytes = _dir_size_bytes(self.sandbox.handoff_dir(hid))
                self.sandbox.check_quotas(0)
                if size_bytes > self.sandbox.disk_quota_bytes():
                    self.sandbox.wipe_handoff(hid)
                    raise QuotaExceededError("unpacked handoff exceeds per-handoff disk quota", 507)

                existing = self.auth.get_handoff_owner(hid, caller["user_id"])
                ws_id = existing["workspace_id"] if existing else f"hf_{hid[-10:]}"
                eff_ws_name = ws_name or (manifest.get("workspace_state") or {}).get("workspace_name") or f"Handoff ({dev_name})"
                try:
                    self.workspaces.get_workspace(caller["user_id"], ws_id)
                except WorkspaceError:
                    self.workspaces.create_workspace(
                        caller["user_id"],
                        name=eff_ws_name,
                        workspace_id=ws_id,
                        default_profile="auto",
                        custom_root=str(repo_dir),
                        custom_home=str(state_dir),
                        handoff_id=hid,
                    )

                now = time.time()
                # Import most recent PC TUI session history into RunManager so Web UI & continue_session show it immediately
                sess_dir = Path(state_dir) / "sessions"
                if sess_dir.is_dir() and not self.runner.list_runs(caller["user_id"], ws_id, limit=1):
                    jls = sorted(sess_dir.glob("*.jsonl"), key=lambda p: p.stat().st_mtime, reverse=True)
                    if jls:
                        try:
                            sid = jls[0].stem
                            for idx, ln in enumerate(jls[0].read_text(encoding="utf-8", errors="replace").splitlines()):
                                if not ln.strip():
                                    continue
                                row = json.loads(ln)
                                msgs = row.get("messages") or []
                                u_raw = str((msgs[0] or {}).get("content") or "") if msgs else ""
                                prompt_txt = ""
                                if u_raw.startswith("TASK\n"):
                                    prompt_txt = u_raw.split("\n\nCYCLE ", 1)[0][5:].strip()
                                ans_txt = ""
                                for m in reversed(msgs):
                                    if m.get("role") == "assistant" and isinstance(m.get("content"), list):
                                        ans_txt = "".join(b.get("text", "") for b in m["content"] if isinstance(b, dict) and b.get("type") == "text").strip()
                                        if ans_txt:
                                            break
                                if prompt_txt and ans_txt:
                                    rid = f"hf_{uuid.uuid4().hex[:10]}"
                                    ts = now - max(0, 10 - idx)
                                    self.runner._save_run({
                                        "id": rid, "run_id": rid, "owner_id": caller["user_id"],
                                        "workspace_id": ws_id, "prompt": prompt_txt,
                                        "mode": "auto", "requested_profile": "auto", "resolved_profile": "code",
                                        "status": "done", "session_id": sid, "result": ans_txt,
                                        "source": "handoff", "created_at": ts, "finished_at": ts,
                                        "events_path": str(self.runner._events_path(state_dir, rid)),
                                    })
                        except Exception:
                            pass

                exp = now + self.sandbox.ttl_seconds()
                meta = {
                    "handoff_id": hid,
                    "workspace_id": ws_id,
                    "workspace_name": eff_ws_name,
                    "owner_id": caller["user_id"],
                    "device_name": dev_name,
                    "repo_mode": manifest.get("repo_mode", "plain"),
                    "git": manifest.get("git"),
                    "base_snapshot_hashes": manifest.get("base_snapshot_hashes") or {},
                    "skipped_files": manifest.get("skipped_files") or [],
                    "status": "active",
                    "size_bytes": size_bytes,
                    "created_at": now,
                    "updated_at": now,
                    "expires_at": exp,
                    "last_bundle_sha256": "",
                }
                self.sandbox.write_meta(hid, meta)
                self.auth.register_handoff(hid, caller["user_id"], ws_id, dev_name, status="active")
                self._emit("handoff_created", {"handoff_id": hid, "workspace_id": ws_id, "device_name": dev_name, "owner_id": caller["user_id"]})
                self._json(handler, 201, {
                    "handoff_id": hid,
                    "workspace_id": ws_id,
                    "web_url": f"{self._public_base(handler)}/?workspace={ws_id}",
                    "files_count": len(manifest.get("files") or []),
                    "size_bytes": size_bytes,
                    "skipped_files": manifest.get("skipped_files") or [],
                    "expires_at": exp,
                })
                return True

            if path == "/v1/handoffs/workspaces" and method == "GET":
                caller = self.auth.authenticate_headers(handler.headers)
                wss = self.workspaces.list_workspaces(caller["user_id"])
                by_ws = {r["workspace_id"]: r for r in self.auth.list_handoffs(caller["user_id"])}
                items = []
                for w in wss:
                    hr = by_ws.get(w["id"])
                    items.append({
                        "workspace_id": w["id"],
                        "name": w.get("name", w["id"]),
                        "handoff_id": hr["handoff_id"] if hr else "",
                        "kind": "ephemeral" if hr else "phone_workspace",
                        "updated_at": w.get("updated_at"),
                    })
                self._json(handler, 200, {"workspaces": items})
                return True

            if path == "/v1/handoffs/from-workspace" and method == "POST":
                caller = self.auth.authenticate_headers(handler.headers)
                d = self._read_json(handler)
                wid = str(d.get("workspace_id") or "").strip()
                if not wid:
                    self._err(handler, 400, "missing_workspace_id", "workspace_id is required")
                    return True
                ws = self.workspaces.get_workspace(caller["user_id"], wid)
                by_ws = {r["workspace_id"]: r for r in self.auth.list_handoffs(caller["user_id"])}
                if wid in by_ws and self.sandbox.read_meta(by_ws[wid]["handoff_id"]):
                    self._json(handler, 200, {"handoff_id": by_ws[wid]["handoff_id"], "workspace_id": wid})
                    return True
                hid = f"hf_{uuid.uuid4().hex[:12]}"
                now = time.time()
                meta = {
                    "handoff_id": hid,
                    "workspace_id": wid,
                    "workspace_name": ws.get("name", wid),
                    "owner_id": caller["user_id"],
                    "device_name": "Phone",
                    "repo_mode": "git" if ws.get("has_git") else "plain",
                    "git": None,
                    "workspace_root": ws["root"],
                    "workspace_state_dir": ws["home"],
                    "base_snapshot_hashes": {},
                    "skipped_files": [],
                    "status": "active",
                    "size_bytes": _dir_size_bytes(ws["root"]),
                    "created_at": now,
                    "updated_at": now,
                    "expires_at": now + self.sandbox.ttl_seconds(),
                    "last_bundle_sha256": "",
                }
                self.sandbox.write_meta(hid, meta)
                self.auth.register_handoff(hid, caller["user_id"], wid, "Phone", status="active")
                self._json(handler, 201, {"handoff_id": hid, "workspace_id": wid})
                return True

            if path == "/v1/handoffs" and method == "GET":
                caller = self.auth.authenticate_headers(handler.headers)
                rows = self.auth.list_handoffs(caller["user_id"])
                out = []
                for r in rows:
                    m = self.sandbox.read_meta(r["handoff_id"])
                    if not m:
                        continue
                    _, added, modified, deleted = compute_server_delta(
                        self.sandbox.repo_dir(r["handoff_id"]),
                        m.get("base_snapshot_hashes") or {},
                    )
                    out.append({
                        "handoff_id": m["handoff_id"],
                        "workspace_id": m["workspace_id"],
                        "workspace_name": m.get("workspace_name", ""),
                        "device_name": m.get("device_name", ""),
                        "repo_mode": m.get("repo_mode", "plain"),
                        "git": m.get("git"),
                        "status": m.get("status", "active"),
                        "changed_files_count": len(added) + len(modified) + len(deleted),
                        "size_bytes": _dir_size_bytes(self.sandbox.handoff_dir(r["handoff_id"])),
                        "created_at": m.get("created_at"),
                        "updated_at": m.get("updated_at"),
                        "expires_at": m.get("expires_at"),
                    })
                self._json(handler, 200, {"handoffs": out})
                return True

            if path == "/v1/handoffs/events" and method == "GET":
                caller = self.auth.authenticate_headers(handler.headers)
                raw_since = handler.headers.get("Last-Event-ID") or (qs.get("since") or ["0"])[0]
                since_id = int(raw_since) if str(raw_since).isdigit() else 0
                handler.send_response(200)
                handler.send_header("Content-Type", "text/event-stream")
                handler.send_header("Cache-Control", "no-cache")
                handler.send_header("Connection", "close")
                self._cors(handler)
                handler.end_headers()
                handler.close_connection = True
                try:
                    last = since_id
                    while True:
                        with self._ev_cond:
                            evs = [e for e in self._events if e["id"] > last and e["data"].get("owner_id") == caller["user_id"]]
                            if not evs:
                                if not self._ev_cond.wait(timeout=15.0):
                                    handler.wfile.write(b": keepalive\n\n")
                                    handler.wfile.flush()
                                    continue
                                evs = [e for e in self._events if e["id"] > last and e["data"].get("owner_id") == caller["user_id"]]
                        for ev in evs:
                            msg = f"id: {ev['id']}\nevent: {ev['type']}\ndata: {json.dumps(ev['data'])}\n\n"
                            handler.wfile.write(msg.encode("utf-8"))
                            handler.wfile.flush()
                            last = ev["id"]
                except (BrokenPipeError, ConnectionResetError, OSError):
                    pass
                return True

            m_hf = re.fullmatch(r"/v1/handoffs/([^/]+)(?:/(status|pull|ack-wipe))?", path)
            if m_hf:
                hid = urllib.parse.unquote(m_hf.group(1))
                act = m_hf.group(2)
                caller, rec, meta = self._require_owner(handler, hid)
                ws_id = meta["workspace_id"]
                try:
                    ws = self.workspaces.get_workspace(caller["user_id"], ws_id)
                except WorkspaceError:
                    ws = {}

                if method == "GET" and act == "status":
                    r_dir = meta.get("workspace_root") or self.sandbox.repo_dir(hid)
                    s_dir = meta.get("workspace_state_dir") or self.sandbox.state_dir(hid)
                    _, added, modified, deleted = compute_server_delta(
                        r_dir,
                        meta.get("base_snapshot_hashes") or {},
                    )
                    with tempfile.NamedTemporaryFile(suffix=".tar.gz", delete=False) as tf:
                        tmp_tar = tf.name
                    try:
                        _, _, diff_preview = pack_delta_bundle(
                            r_dir,
                            meta.get("base_snapshot_hashes") or {},
                            tmp_tar,
                            workspace_id=ws_id,
                            workspace_name=meta.get("workspace_name", ""),
                            state_dir=s_dir,
                        )
                    finally:
                        if os.path.exists(tmp_tar):
                            os.unlink(tmp_tar)
                    self._json(handler, 200, {
                        "handoff_id": hid,
                        "workspace_id": ws_id,
                        "status": meta.get("status", "active"),
                        "added": added,
                        "modified": modified,
                        "deleted": deleted,
                        "diff_preview": diff_preview[:24000],
                        "active_runs": 1 if ws.get("active_run_id") else 0,
                        "size_bytes": _dir_size_bytes(r_dir),
                    })
                    return True

                if method == "GET" and act == "pull":
                    force = (qs.get("force") or ["0"])[0] == "1"
                    if ws.get("active_run_id") and not force:
                        self._err(handler, 409, "workspace_busy", "agent run is currently active in this workspace")
                        return True
                    include_state = (qs.get("include_state") or ["1"])[0] != "0"
                    r_dir = meta.get("workspace_root") or self.sandbox.repo_dir(hid)
                    s_dir = meta.get("workspace_state_dir") or self.sandbox.state_dir(hid)
                    with tempfile.NamedTemporaryFile(suffix=".tar.gz", delete=False) as tf:
                        tmp_tar = tf.name
                    try:
                        _, bundle_sha, _ = pack_delta_bundle(
                            r_dir,
                            meta.get("base_snapshot_hashes") or {},
                            tmp_tar,
                            workspace_id=ws_id,
                            workspace_name=meta.get("workspace_name", ""),
                            state_dir=s_dir if include_state else None,
                        )
                        raw_bytes = Path(tmp_tar).read_bytes()
                    finally:
                        if os.path.exists(tmp_tar):
                            os.unlink(tmp_tar)

                    meta["status"] = "pulled_pending_wipe"
                    meta["last_bundle_sha256"] = bundle_sha
                    meta["updated_at"] = time.time()
                    self.sandbox.write_meta(hid, meta)
                    self.auth.update_handoff_status(hid, "pulled_pending_wipe", last_bundle_sha256=bundle_sha)

                    handler.send_response(200)
                    handler.send_header("Content-Type", "application/gzip")
                    handler.send_header("Content-Length", str(len(raw_bytes)))
                    handler.send_header("X-Swades-Bundle-SHA256", bundle_sha)
                    handler.send_header("X-Swades-Handoff-Id", hid)
                    self._cors(handler)
                    handler.end_headers()
                    handler.wfile.write(raw_bytes)
                    return True

                if method == "POST" and act == "ack-wipe":
                    d = self._read_json(handler)
                    b_sha = str(d.get("bundle_sha256") or "").strip().lower()
                    expected = (meta.get("last_bundle_sha256") or rec.get("last_bundle_sha256") or "").strip().lower()
                    if not b_sha or not expected or b_sha != expected:
                        self._err(handler, 409, "bundle_sha_mismatch", "bundle_sha256 mismatch or pull not completed")
                        return True
                    if ws.get("active_run_id"):
                        self._err(handler, 409, "workspace_busy", "cannot wipe while run is active")
                        return True
                    freed = self.sandbox.wipe_handoff(hid)
                    try:
                        self.workspaces.delete_workspace(caller["user_id"], ws_id)
                    except WorkspaceError:
                        pass
                    self.auth.update_handoff_status(hid, "wiped")
                    self._emit("handoff_wiped", {"handoff_id": hid, "workspace_id": ws_id, "owner_id": caller["user_id"]})
                    self._json(handler, 200, {"wiped": True, "freed_bytes": freed})
                    return True

                if method == "DELETE" and not act:
                    if ws.get("active_run_id"):
                        try:
                            self.runner.cancel_run(caller["user_id"], ws["active_run_id"])
                        except Exception:
                            pass
                    freed = self.sandbox.wipe_handoff(hid)
                    try:
                        self.workspaces.delete_workspace(caller["user_id"], ws_id)
                    except WorkspaceError:
                        pass
                    self.auth.update_handoff_status(hid, "wiped")
                    self._emit("handoff_wiped", {"handoff_id": hid, "workspace_id": ws_id, "owner_id": caller["user_id"]})
                    self._json(handler, 200, {"wiped": True, "freed_bytes": freed})
                    return True

        except AuthError as exc:
            self._err(handler, exc.status, exc.code, exc.message)
            return True
        except QuotaExceededError as exc:
            self._err(handler, exc.status, "quota_exceeded", str(exc))
            return True
        except PackError as exc:
            self._err(handler, 400, "invalid_bundle", str(exc))
            return True
        except Exception as exc:
            self._err(handler, 500, "internal_error", str(exc))
            return True
        return False
