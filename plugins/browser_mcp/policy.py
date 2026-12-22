import ipaddress
import re
import socket
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import urlparse

PRESETS = ("review", "auto", "turbo")
ACTIONS = ("allow", "ask", "deny")

SENSITIVE_GOOGLE = frozenset({
    "accounts.google.com",
    "myaccount.google.com",
    "mail.google.com",
    "docs.google.com",
    "drive.google.com",
    "calendar.google.com",
    "chat.google.com",
    "colab.research.google.com",
    "console.cloud.google.com",
})

HARD_BLOCKED_HOSTS = frozenset({
    "accounts.google.com",
    "myaccount.google.com",
    "pay.google.com",
    "checkout.stripe.com",
    "js.stripe.com",
    "login.microsoftonline.com",
    "appleid.apple.com",
})

BLOCKED_DOWNLOAD_EXTS = frozenset({
    ".exe", ".dmg", ".pkg", ".msi", ".bat", ".cmd", ".ps1", ".sh",
    ".dll", ".so", ".dylib", ".html", ".svg", ".xml", ".wasm",
})

LOOPBACK_HOSTS = frozenset({"localhost", "127.0.0.1", "::1", "[::1]"})

MAX_STAGED_FILES = 20
MAX_FILE_BYTES = 50 * 1024 * 1024
MAX_TOTAL_UPLOAD_BYTES = 100 * 1024 * 1024

_SECRET_PATTERNS = (
    (re.compile(r"(?i)\b(authorization|cookie|set-cookie|x-api-key|x-auth-token)\s*:\s*[^\r\n]+"), r"\1: [REDACTED]"),
    (re.compile(r"(?i)\b(bearer)\s+[A-Za-z0-9._\-+/=]{8,}"), r"\1 [REDACTED]"),
    (re.compile(r"\beyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{6,}\b"), "[REDACTED_JWT]"),
    (re.compile(r"(?i)([?&](?:access_token|token|api_key|key|secret|password|auth)=)[^&\s\"']+"), r"\1[REDACTED]"),
)


def scrub_secrets(text):
    out = str(text or "")
    for pat, repl in _SECRET_PATTERNS:
        out = pat.sub(repl, out)
    return out


def unwrap_url(url):
    u = str(url or "").strip()
    while u.lower().startswith("view-source:"):
        u = u[12:].strip()
    return u


def _host_port(url):
    p = urlparse(unwrap_url(url))
    host = (p.hostname or "").lower().rstrip(".")
    if host.startswith("[") and host.endswith("]"):
        host = host[1:-1]
    return p.scheme.lower(), host, p.port


def _is_loopback(host):
    if host in LOOPBACK_HOSTS:
        return True
    try:
        addr = ipaddress.ip_address(host)
        if addr.version == 6 and addr.ipv4_mapped:
            addr = addr.ipv4_mapped
        return addr.is_loopback
    except ValueError:
        return False


def _is_metadata_or_private_lan(host):
    if not host or _is_loopback(host):
        return False
    try:
        addr = ipaddress.ip_address(host)
        if addr.version == 6 and addr.ipv4_mapped:
            addr = addr.ipv4_mapped
        return addr.is_link_local or addr.is_private or addr.is_reserved or addr.is_multicast
    except ValueError:
        return False


def _resolves_non_public_non_loopback(host):
    if not host or _is_loopback(host):
        return False
    try:
        infos = socket.getaddrinfo(host, None, type=socket.SOCK_STREAM)
    except OSError:
        return False
    for info in infos:
        raw = info[4][0].split("%")[0]
        try:
            addr = ipaddress.ip_address(raw)
        except ValueError:
            continue
        if addr.version == 6 and addr.ipv4_mapped:
            addr = addr.ipv4_mapped
        if not addr.is_global and not addr.is_loopback:
            return True
    return False


def _matches_domain(host, domains):
    return any(host == d or host.endswith("." + d) for d in domains)


def is_masked_frame(url):
    _, host, _ = _host_port(url)
    if not host:
        return False
    if _matches_domain(host, HARD_BLOCKED_HOSTS):
        return True
    return any(tok in host for tok in ("stripe.com", "accounts.google", "okta.com", "auth0.com", "paypal.com"))


@dataclass
class Policy:
    preset: str = "auto"
    execute_rules: dict = field(default_factory=dict)
    download_rules: dict = field(default_factory=dict)
    conv_allow_execute: set = field(default_factory=set)
    task_allow_execute: set = field(default_factory=set)
    conv_allow_download: set = field(default_factory=set)
    task_allow_download: set = field(default_factory=set)
    staged_files: list = field(default_factory=list)
    allow_private_lan: bool = False

    def __post_init__(self):
        if self.preset not in PRESETS:
            self.preset = "auto"
        self.execute_rules = {str(k).strip().lower().rstrip("."): v for k, v in self.execute_rules.items()}
        self.download_rules = {str(k).strip().lower().rstrip("."): v for k, v in self.download_rules.items()}

    def _table(self, kind):
        if kind == "download":
            return self.download_rules, self.conv_allow_download, self.task_allow_download
        return self.execute_rules, self.conv_allow_execute, self.task_allow_execute

    def target_key(self, url):
        _, host, port = _host_port(url)
        if _is_loopback(host) and port:
            return f"[{host}]:{port}" if ":" in host else f"{host}:{port}"
        return host

    def evaluate_url(self, url, kind="execute", check_dns=False):
        scheme, host, port = _host_port(url)
        if scheme not in ("http", "https") or not host:
            return "deny"
        if _matches_domain(host, HARD_BLOCKED_HOSTS):
            return "deny"
        if not self.allow_private_lan:
            if _is_metadata_or_private_lan(host):
                return "deny"
            if check_dns and _resolves_non_public_non_loopback(host):
                return "deny"
        rules, conv_allow, task_allow = self._table(kind)
        if _is_loopback(host):
            port_key = f"[{host}]:{port}" if (port and ":" in host) else (f"{host}:{port}" if port else host)
            bare_keys = (host, f"[{host}]") if ":" in host else (host,)
            if rules.get(port_key) == "deny" or any(rules.get(b) == "deny" for b in bare_keys):
                return "deny"
            if rules.get(port_key) == "allow" or any(rules.get(b) == "allow" for b in bare_keys):
                return "allow"
            if port_key in conv_allow or port_key in task_allow or any(b in conv_allow or b in task_allow for b in bare_keys):
                return "allow"
            return "allow" if self.preset == "turbo" else "ask"
        if _matches_domain(host, SENSITIVE_GOOGLE):
            parts = host.split(".")
            sub_candidates = [".".join(parts[i:]) for i in range(len(parts)) if _matches_domain(".".join(parts[i:]), SENSITIVE_GOOGLE)]
            if any(rules.get(c) == "deny" for c in sub_candidates):
                return "deny"
            if any(rules.get(c) == "allow" for c in sub_candidates):
                return "allow"
            if any(c in conv_allow or c in task_allow for c in sub_candidates):
                return "allow"
            return "ask"
        parts = host.split(".")
        candidates = [".".join(parts[i:]) for i in range(len(parts))]
        if any(rules.get(c) == "deny" for c in candidates):
            return "deny"
        if any(rules.get(c) == "allow" for c in candidates):
            return "allow"
        if any(c in conv_allow or c in task_allow for c in candidates):
            return "allow"
        return "allow" if self.preset == "turbo" else "ask"

    def grant(self, scope, target, kind="execute"):
        key = target.strip().lower().rstrip(".")
        if "://" in key:
            key = self.target_key(key)
        rules, conv_allow, task_allow = self._table(kind)
        if scope == "once":
            task_allow.add(key)
        elif scope == "conv":
            conv_allow.add(key)
        elif scope == "always":
            rules[key] = "allow"
        elif scope == "deny":
            rules[key] = "deny"

    def clear_task_grants(self):
        self.task_allow_execute.clear()
        self.task_allow_download.clear()

    def validate_upload(self, file_paths):
        if not file_paths:
            raise PermissionError("no files provided for upload")
        if len(file_paths) > MAX_STAGED_FILES:
            raise PermissionError(f"upload exceeds {MAX_STAGED_FILES} file cap")
        staged = {Path(p).resolve() for p in self.staged_files}
        resolved, total = [], 0
        for fp in file_paths:
            p = Path(fp).resolve()
            if p not in staged:
                raise PermissionError(f"file not staged for task: {p.name}")
            if not p.is_file():
                raise PermissionError(f"missing staged file: {p.name}")
            size = p.stat().st_size
            if size > MAX_FILE_BYTES:
                raise PermissionError(f"{p.name} exceeds 50 MiB limit")
            total += size
            resolved.append(p)
        if total > MAX_TOTAL_UPLOAD_BYTES:
            raise PermissionError("total upload exceeds 100 MiB limit")
        return resolved

    def validate_download(self, url, filename):
        clean_name = str(filename or "").split("?", 1)[0].split("#", 1)[0].strip().rstrip(".")
        ext = Path(clean_name).suffix.lower()
        if ext in BLOCKED_DOWNLOAD_EXTS:
            return "deny"
        u = unwrap_url(url)
        if u.lower().startswith(("data:", "blob:")):
            return "ask"
        return self.evaluate_url(u, kind="download")
