import base64
import hashlib
import hmac
import json
import os
import re
import time

OWNER_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,63}$")


class AuthError(Exception):
    def __init__(self, code, message, status=401):
        super().__init__(message)
        self.code = code
        self.message = message
        self.status = status


def _b64d(seg):
    pad = "=" * (-len(seg) % 4)
    return base64.urlsafe_b64decode(seg + pad)


def validate_startup_security(bind_host):
    cloud = os.environ.get("SWADES_CLOUD_MODE") == "1"
    tok = os.environ.get("SWADES_API_TOKEN", "")
    sec = os.environ.get("SWADES_JWT_SECRET", "")
    if cloud and not (tok or sec) and bind_host != "127.0.0.1":
        raise RuntimeError("SWADES_CLOUD_MODE=1 requires SWADES_API_TOKEN or SWADES_JWT_SECRET unless bound to 127.0.0.1")


def authenticate_headers(headers):
    tok = os.environ.get("SWADES_API_TOKEN", "")
    sec = os.environ.get("SWADES_JWT_SECRET", "")
    if not tok and not sec:
        if os.environ.get("SWADES_CLOUD_MODE") == "1":
            raise AuthError("unauthorized", "server auth not configured", 401)
        return "default"
    raw = ""
    if headers:
        raw = headers.get("Authorization") or headers.get("authorization") or ""
    if not raw.startswith("Bearer "):
        raise AuthError("unauthorized", "missing bearer token", 401)
    bearer = raw[7:].strip()
    if not bearer:
        raise AuthError("unauthorized", "empty bearer token", 401)
    if sec and bearer.count(".") == 2:
        try:
            h_s, p_s, sig_s = bearer.split(".")
            hdr = json.loads(_b64d(h_s))
            if hdr.get("alg") != "HS256":
                raise ValueError("unsupported alg")
            expected = hmac.new(sec.encode("utf-8"), f"{h_s}.{p_s}".encode("ascii"), hashlib.sha256).digest()
            if not hmac.compare_digest(_b64d(sig_s), expected):
                raise ValueError("bad signature")
            claims = json.loads(_b64d(p_s))
            exp = claims.get("exp")
            if exp is not None and float(exp) < time.time():
                raise AuthError("token_expired", "jwt expired", 401)
            sub = str(claims.get("sub") or "").strip()
            if not OWNER_RE.fullmatch(sub):
                raise AuthError("invalid_subject", "invalid jwt sub", 401)
            return sub
        except AuthError:
            raise
        except Exception:
            raise AuthError("unauthorized", "invalid jwt", 401)
    if tok and hmac.compare_digest(bearer, tok):
        return "default"
    raise AuthError("unauthorized", "invalid bearer token", 401)
