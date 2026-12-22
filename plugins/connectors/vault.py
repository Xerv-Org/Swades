import base64
import contextlib
import hashlib
import hmac
import json
import os
import sqlite3
import time
import urllib.parse
import urllib.request
from pathlib import Path


def generate_pkce():
    verifier = base64.urlsafe_b64encode(os.urandom(32)).rstrip(b"=").decode("ascii")
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode("ascii")).digest()).rstrip(b"=").decode("ascii")
    return verifier, challenge


def _load_master_key(home_dir, env_key="SWADES_VAULT_KEY"):
    raw = os.environ.get(env_key, "").strip()
    if raw:
        return raw.encode("utf-8")
    key_path = Path(home_dir) / "vault.key"
    key_path.parent.mkdir(parents=True, exist_ok=True)
    if key_path.is_file():
        return key_path.read_bytes()
    secret = os.urandom(32)
    fd = os.open(str(key_path), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        os.write(fd, secret)
    finally:
        os.close(fd)
    return secret


def _keystream(enc_key, nonce, length):
    out = bytearray()
    counter = 0
    while len(out) < length:
        block = hashlib.sha256(enc_key + nonce + counter.to_bytes(4, "big")).digest()
        out.extend(block)
        counter += 1
    return bytes(out[:length])


class TokenVault:
    def __init__(self, home_dir):
        self.home = Path(home_dir)
        self.home.mkdir(parents=True, exist_ok=True)
        self.db_path = self.home / "connectors.db"
        master = _load_master_key(self.home)
        derived = hashlib.pbkdf2_hmac("sha256", master, b"swades-vault-v1", 100_000, 64)
        self._enc_key = derived[:32]
        self._mac_key = derived[32:]
        self._init_db()

    def _conn(self):
        return sqlite3.connect(str(self.db_path), check_same_thread=False)

    def _init_db(self):
        with contextlib.closing(self._conn()) as c:
            c.execute("CREATE TABLE IF NOT EXISTS vault(user TEXT, cid TEXT, blob BLOB, updated_at REAL, PRIMARY KEY(user, cid))")
            c.execute(
                "CREATE TABLE IF NOT EXISTS oauth_states("
                "state TEXT PRIMARY KEY, cid TEXT, user TEXT, code_verifier TEXT, redirect_uri TEXT, expires_at REAL)"
            )
            c.commit()
        if self.db_path.is_file():
            os.chmod(self.db_path, 0o600)

    def save_oauth_state(self, state, cid, user, code_verifier, redirect_uri, ttl=600.0):
        now = time.time()
        with contextlib.closing(self._conn()) as c:
            c.execute("DELETE FROM oauth_states WHERE expires_at < ?", (now,))
            c.execute(
                "INSERT INTO oauth_states(state, cid, user, code_verifier, redirect_uri, expires_at) VALUES(?,?,?,?,?,?)",
                (str(state), str(cid), str(user), str(code_verifier), str(redirect_uri), now + float(ttl)),
            )
            c.commit()

    def pop_oauth_state(self, state, cid):
        now = time.time()
        with contextlib.closing(self._conn()) as c:
            row = c.execute(
                "SELECT cid, user, code_verifier, redirect_uri, expires_at FROM oauth_states WHERE state=?",
                (str(state),),
            ).fetchone()
            c.execute("DELETE FROM oauth_states WHERE state=?", (str(state),))
            c.commit()
        if not row or row[0] != str(cid) or now > float(row[4]):
            return None
        return {"cid": row[0], "user": row[1], "code_verifier": row[2], "redirect_uri": row[3]}

    def encrypt(self, data_dict):
        plain = json.dumps(data_dict, ensure_ascii=False).encode("utf-8")
        nonce = os.urandom(16)
        ks = _keystream(self._enc_key, nonce, len(plain))
        ct = bytes(a ^ b for a, b in zip(plain, ks))
        tag = hmac.new(self._mac_key, nonce + ct, "sha256").digest()
        return nonce + ct + tag

    def decrypt(self, blob):
        if not blob or len(blob) < 48:
            raise ValueError("vault blob too short")
        nonce, ct, tag = blob[:16], blob[16:-32], blob[-32:]
        expected = hmac.new(self._mac_key, nonce + ct, "sha256").digest()
        if not hmac.compare_digest(tag, expected):
            raise ValueError("vault integrity check failed")
        ks = _keystream(self._enc_key, nonce, len(ct))
        plain = bytes(a ^ b for a, b in zip(ct, ks))
        return json.loads(plain.decode("utf-8"))

    def set_secret(self, user, cid, data):
        blob = self.encrypt(dict(data))
        with contextlib.closing(self._conn()) as c:
            c.execute(
                "INSERT INTO vault(user, cid, blob, updated_at) VALUES(?,?,?,?) "
                "ON CONFLICT(user, cid) DO UPDATE SET blob=excluded.blob, updated_at=excluded.updated_at",
                (str(user), str(cid), blob, time.time()),
            )
            c.commit()

    def get_secret(self, user, cid):
        with contextlib.closing(self._conn()) as c:
            row = c.execute("SELECT blob FROM vault WHERE user=? AND cid=?", (str(user), str(cid))).fetchone()
        if not row:
            return {}
        return self.decrypt(row[0])

    def delete_secret(self, user, cid):
        with contextlib.closing(self._conn()) as c:
            c.execute("DELETE FROM vault WHERE user=? AND cid=?", (str(user), str(cid)))
            c.commit()

    def ensure_fresh(self, user, cid, token_url="", client_id="", client_secret=""):
        sec = self.get_secret(user, cid)
        if not sec:
            return {}
        exp = float(sec.get("expires_at") or 0)
        if exp and time.time() >= exp - 60 and sec.get("refresh_token") and token_url:
            params = {
                "grant_type": "refresh_token",
                "refresh_token": sec["refresh_token"],
                "client_id": client_id or sec.get("client_id", ""),
            }
            c_sec = client_secret or sec.get("client_secret", "")
            if c_sec:
                params["client_secret"] = c_sec
            body = urllib.parse.urlencode(params).encode("utf-8")
            req = urllib.request.Request(token_url, data=body, headers={"Content-Type": "application/x-www-form-urlencoded", "User-Agent": "swades-connectors/1.0"}, method="POST")
            with urllib.request.urlopen(req, timeout=15) as r:
                refreshed = json.loads(r.read().decode("utf-8", "replace"))
            sec["access_token"] = refreshed["access_token"]
            sec["auth_type"] = "oauth2"
            if refreshed.get("refresh_token"):
                sec["refresh_token"] = refreshed["refresh_token"]
            if refreshed.get("expires_in"):
                sec["expires_at"] = time.time() + float(refreshed["expires_in"])
            self.set_secret(user, cid, sec)
        return sec
