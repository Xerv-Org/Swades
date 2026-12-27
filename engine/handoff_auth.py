"""RFC 8628-style Device Authorization Flow, token store, and handoff ownership registry."""

import datetime
import hashlib
import hmac
import json
import os
import secrets
import sqlite3
import time
import urllib.request
from pathlib import Path

from engine.auth import AuthError, authenticate_headers

ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"


def _hash_token(raw_token):
    return hashlib.sha256(str(raw_token).encode("utf-8")).hexdigest()


def hash_password(password, salt=None):
    salt_b = salt if salt is not None else secrets.token_bytes(16)
    dk = hashlib.pbkdf2_hmac("sha256", str(password).encode("utf-8"), salt_b, 200_000)
    return f"{salt_b.hex()}:{dk.hex()}"


def verify_password(password, stored):
    try:
        s_hex, dk_hex = str(stored).split(":", 1)
        dk = hashlib.pbkdf2_hmac("sha256", str(password).encode("utf-8"), bytes.fromhex(s_hex), 200_000)
        return hmac.compare_digest(dk.hex(), dk_hex)
    except Exception:
        return False


class HandoffAuthStore:
    def __init__(self, db_path):
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._init_db()

    def _conn(self):
        conn = sqlite3.connect(str(self.db_path), timeout=15)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL")
        return conn

    def _init_db(self):
        with self._conn() as conn:
            conn.execute(
                """CREATE TABLE IF NOT EXISTS users (
                    user_id TEXT PRIMARY KEY,
                    username TEXT UNIQUE,
                    password_hash TEXT NOT NULL,
                    created_at TEXT NOT NULL
                )"""
            )
            conn.execute(
                """CREATE TABLE IF NOT EXISTS device_codes (
                    device_code TEXT PRIMARY KEY,
                    user_code TEXT UNIQUE NOT NULL,
                    device_name TEXT NOT NULL,
                    status TEXT NOT NULL,
                    user_id TEXT,
                    expires_at REAL NOT NULL,
                    created_at REAL NOT NULL
                )"""
            )
            conn.execute(
                """CREATE TABLE IF NOT EXISTS tokens (
                    token_hash TEXT PRIMARY KEY,
                    user_id TEXT NOT NULL,
                    device_name TEXT NOT NULL,
                    scopes TEXT NOT NULL,
                    created_at REAL NOT NULL,
                    last_used_at REAL NOT NULL,
                    revoked INTEGER NOT NULL DEFAULT 0
                )"""
            )
            conn.execute(
                """CREATE TABLE IF NOT EXISTS handoff_owners (
                    handoff_id TEXT PRIMARY KEY,
                    user_id TEXT NOT NULL,
                    workspace_id TEXT NOT NULL,
                    device_name TEXT NOT NULL,
                    status TEXT NOT NULL,
                    last_bundle_sha256 TEXT DEFAULT '',
                    created_at REAL NOT NULL,
                    updated_at REAL NOT NULL
                )"""
            )

    def ensure_user(self, user_id, username=None):
        uid = str(user_id).strip()
        uname = str(username or uid).strip()
        now = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        with self._conn() as conn:
            row = conn.execute("SELECT user_id, username FROM users WHERE user_id = ?", (uid,)).fetchone()
            if row:
                return dict(row)
            conn.execute(
                "INSERT OR IGNORE INTO users (user_id, username, password_hash, created_at) VALUES (?, ?, ?, ?)",
                (uid, uname, hash_password(secrets.token_hex(16)), now),
            )
        return {"user_id": uid, "username": uname}

    def start_device_flow(self, device_name="PC", base_url="http://127.0.0.1:6081"):
        dc = secrets.token_urlsafe(24)
        part1 = "".join(secrets.choice(ALPHABET) for _ in range(4))
        part2 = "".join(secrets.choice(ALPHABET) for _ in range(4))
        uc = f"{part1}-{part2}"
        now = time.time()
        exp = now + 600.0
        with self._conn() as conn:
            conn.execute(
                "INSERT INTO device_codes (device_code, user_code, device_name, status, user_id, expires_at, created_at) VALUES (?, ?, ?, 'pending', '', ?, ?)",
                (dc, uc, str(device_name or "PC")[:64], exp, now),
            )
        base = str(base_url or "").rstrip("/")
        return {
            "device_code": dc,
            "user_code": uc,
            "verification_url": f"{base}/?device_code={uc}",
            "expires_in": 600,
            "interval": 3,
        }

    def approve_device_code(self, user_code, user_id, username=None):
        uc = str(user_code or "").strip().upper()
        self.ensure_user(user_id, username=username or user_id)
        now = time.time()
        with self._conn() as conn:
            row = conn.execute("SELECT * FROM device_codes WHERE user_code = ?", (uc,)).fetchone()
            if not row or row["expires_at"] < now or row["status"] != "pending":
                raise AuthError("invalid_code", "invalid or expired user_code", 400)
            conn.execute(
                "UPDATE device_codes SET status = 'approved', user_id = ? WHERE user_code = ?",
                (str(user_id), uc),
            )
        return {"ok": True, "user_code": uc, "user_id": str(user_id), "device_name": row["device_name"]}

    def poll_device_code(self, device_code):
        dc = str(device_code or "").strip()
        now = time.time()
        with self._conn() as conn:
            row = conn.execute("SELECT * FROM device_codes WHERE device_code = ?", (dc,)).fetchone()
            if not row:
                raise AuthError("invalid_device_code", "unknown device_code", 404)
            if row["expires_at"] < now:
                conn.execute("DELETE FROM device_codes WHERE device_code = ?", (dc,))
                raise AuthError("expired_token", "device_code expired", 400)
            if row["status"] == "pending":
                return {"status": "pending"}
            if row["status"] != "approved":
                raise AuthError("access_denied", "device authorization denied or already used", 400)
            uid = row["user_id"]
            dev = row["device_name"]
            # Consume immediately so single-use
            conn.execute("DELETE FROM device_codes WHERE device_code = ?", (dc,))
            raw_tok = f"swd_{secrets.token_hex(16)}"
            conn.execute(
                "INSERT INTO tokens (token_hash, user_id, device_name, scopes, created_at, last_used_at, revoked) VALUES (?, ?, ?, 'handoff', ?, ?, 0)",
                (_hash_token(raw_tok), uid, dev, now, now),
            )
            u = conn.execute("SELECT username FROM users WHERE user_id = ?", (uid,)).fetchone()
            uname = u["username"] if u else uid
        return {"status": "approved", "token": raw_tok, "user_id": uid, "username": uname}

    def authenticate_headers(self, headers):
        raw = ""
        if headers:
            raw = headers.get("Authorization") or headers.get("authorization") or ""
        if raw.startswith("Bearer "):
            bearer = raw[7:].strip()
            if bearer.startswith("swd_"):
                th = _hash_token(bearer)
                with self._conn() as conn:
                    row = conn.execute(
                        "SELECT t.user_id, t.device_name, u.username FROM tokens t LEFT JOIN users u ON t.user_id = u.user_id WHERE t.token_hash = ? AND t.revoked = 0",
                        (th,),
                    ).fetchone()
                    if not row:
                        raise AuthError("unauthorized", "invalid or revoked device token", 401)
                    conn.execute("UPDATE tokens SET last_used_at = ? WHERE token_hash = ?", (time.time(), th))
                    return {"user_id": row["user_id"], "username": row["username"] or row["user_id"], "device_name": row["device_name"]}
        # Fallback to Swades daemon auth (JWT / SWADES_API_TOKEN / local default)
        try:
            uid = authenticate_headers(headers)
            self.ensure_user(uid, username=uid)
            return {"user_id": uid, "username": uid, "device_name": "server"}
        except AuthError:
            # Optional NeTuArk OAuth/Bearer identity check when configured
            ntk_url = os.environ.get("SWADES_NETUARK_USERINFO_URL", "").strip()
            if ntk_url and raw.startswith("Bearer "):
                bearer = raw[7:].strip()
                try:
                    req = urllib.request.Request(ntk_url, headers={"Authorization": f"Bearer {bearer}", "Accept": "application/json"})
                    with urllib.request.urlopen(req, timeout=5) as r:
                        info = json.loads(r.read().decode("utf-8") or "{}")
                    n_uid = info.get("user_id") or info.get("id") or info.get("sub")
                    if n_uid:
                        mapped = f"netuark:{n_uid}"
                        self.ensure_user(mapped, username=info.get("username") or mapped)
                        return {"user_id": mapped, "username": info.get("username") or mapped, "device_name": "netuark"}
                except Exception:
                    pass
            raise

    def revoke_bearer(self, headers):
        raw = ""
        if headers:
            raw = headers.get("Authorization") or headers.get("authorization") or ""
        if raw.startswith("Bearer "):
            th = _hash_token(raw[7:].strip())
            with self._conn() as conn:
                conn.execute("UPDATE tokens SET revoked = 1 WHERE token_hash = ?", (th,))
        return {"ok": True}

    def register_handoff(self, handoff_id, user_id, workspace_id, device_name, status="active"):
        now = time.time()
        with self._conn() as conn:
            conn.execute(
                """INSERT OR REPLACE INTO handoff_owners
                   (handoff_id, user_id, workspace_id, device_name, status, last_bundle_sha256, created_at, updated_at)
                   VALUES (?, ?, ?, ?, ?, COALESCE((SELECT last_bundle_sha256 FROM handoff_owners WHERE handoff_id = ?), ''), COALESCE((SELECT created_at FROM handoff_owners WHERE handoff_id = ?), ?), ?)""",
                (handoff_id, str(user_id), str(workspace_id), str(device_name or "PC"), status, handoff_id, handoff_id, now, now),
            )

    def get_handoff_owner(self, handoff_id, user_id):
        with self._conn() as conn:
            row = conn.execute("SELECT * FROM handoff_owners WHERE handoff_id = ?", (handoff_id,)).fetchone()
            if not row or row["user_id"] != str(user_id):
                return None
            return dict(row)

    def list_handoffs(self, user_id):
        with self._conn() as conn:
            rows = conn.execute(
                "SELECT * FROM handoff_owners WHERE user_id = ? AND status != 'wiped' ORDER BY updated_at DESC",
                (str(user_id),),
            ).fetchall()
            return [dict(r) for r in rows]

    def update_handoff_status(self, handoff_id, status, last_bundle_sha256=None):
        now = time.time()
        with self._conn() as conn:
            if last_bundle_sha256 is not None:
                conn.execute(
                    "UPDATE handoff_owners SET status = ?, last_bundle_sha256 = ?, updated_at = ? WHERE handoff_id = ?",
                    (status, last_bundle_sha256, now, handoff_id),
                )
            else:
                conn.execute(
                    "UPDATE handoff_owners SET status = ?, updated_at = ? WHERE handoff_id = ?",
                    (status, now, handoff_id),
                )
