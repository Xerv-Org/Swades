import base64
import hashlib
import json
import os
import socket
import struct
import threading
import urllib.request
from urllib.parse import urlparse

from plugins.browser_mcp.cursor import CURSOR_JS


def pick_free_port():
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


class SimpleWS:
    def __init__(self, ws_url, timeout=5.0):
        p = urlparse(ws_url)
        host = p.hostname or "127.0.0.1"
        port = p.port or 80
        path = (p.path or "/") + (f"?{p.query}" if p.query else "")
        self.sock = socket.create_connection((host, port), timeout=timeout)
        key = base64.b64encode(os.urandom(16)).decode("ascii")
        req = (
            f"GET {path} HTTP/1.1\r\n"
            f"Host: {host}:{port}\r\n"
            f"Upgrade: websocket\r\n"
            f"Connection: Upgrade\r\n"
            f"Sec-WebSocket-Key: {key}\r\n"
            f"Sec-WebSocket-Version: 13\r\n\r\n"
        )
        self.sock.sendall(req.encode("ascii"))
        buf = b""
        while b"\r\n\r\n" not in buf:
            chunk = self.sock.recv(4096)
            if not chunk:
                raise ConnectionError("ws handshake failed")
            buf += chunk
        if b"101 " not in buf.split(b"\r\n", 1)[0]:
            raise ConnectionError("ws upgrade rejected")
        self._extra = buf.split(b"\r\n\r\n", 1)[1]
        self._lock = threading.Lock()

    def _recv_exact(self, n):
        out = bytearray()
        if self._extra:
            take = min(n, len(self._extra))
            out.extend(self._extra[:take])
            self._extra = self._extra[take:]
        while len(out) < n:
            chunk = self.sock.recv(n - len(out))
            if not chunk:
                raise EOFError("ws closed")
            out.extend(chunk)
        return bytes(out)

    def send_text(self, text):
        data = text.encode("utf-8")
        mask = os.urandom(4)
        header = bytearray([0x81])
        n = len(data)
        if n < 126:
            header.append(0x80 | n)
        elif n < 65536:
            header.append(0x80 | 126)
            header.extend(struct.pack("!H", n))
        else:
            header.append(0x80 | 127)
            header.extend(struct.pack("!Q", n))
        header.extend(mask)
        masked = bytes(b ^ mask[i % 4] for i, b in enumerate(data))
        with self._lock:
            self.sock.sendall(bytes(header) + masked)

    def recv_text(self):
        while True:
            b1, b2 = self._recv_exact(2)
            opcode = b1 & 0x0F
            length = b2 & 0x7F
            if length == 126:
                length = struct.unpack("!H", self._recv_exact(2))[0]
            elif length == 127:
                length = struct.unpack("!Q", self._recv_exact(8))[0]
            if b2 & 0x80:
                mask = self._recv_exact(4)
                raw = self._recv_exact(length)
                payload = bytes(b ^ mask[i % 4] for i, b in enumerate(raw))
            else:
                payload = self._recv_exact(length)
            if opcode == 0x8:
                raise EOFError("ws close frame")
            if opcode == 0x9:
                continue
            if opcode in (0x1, 0x0):
                return payload.decode("utf-8", "replace")

    def close(self):
        try:
            self.sock.close()
        except OSError:
            pass


class CdpSidecar:
    def __init__(self, debug_port, policy=None, download_dir="", approval_cb=None):
        self.port = int(debug_port)
        self.policy = policy
        self.download_dir = str(download_dir or "")
        self.approval_cb = approval_cb
        self.ws = None
        self._id = 0
        self._stop = threading.Event()
        self.blocked_downloads = []

    def attach(self):
        if not self.port:
            return False
        try:
            with urllib.request.urlopen(f"http://127.0.0.1:{self.port}/json/list", timeout=2.0) as r:
                targets = json.loads(r.read().decode("utf-8", "replace"))
            ws_url = next((t.get("webSocketDebuggerUrl") for t in targets if t.get("type") == "page" and t.get("webSocketDebuggerUrl")), "")
            if not ws_url:
                return False
            self.ws = SimpleWS(ws_url, timeout=3.0)
            self._call("Page.enable")
            self._call("Page.setBypassCSP", {"enabled": True})
            self._call("Page.addScriptToEvaluateOnNewDocument", {"source": f"({CURSOR_JS})();"})
            if self.download_dir:
                self._call("Browser.setDownloadBehavior", {"behavior": "allowAndName", "downloadPath": self.download_dir, "eventsEnabled": True})
            threading.Thread(target=self._listen, daemon=True).start()
            return True
        except Exception:
            self.close()
            return False

    def _call(self, method, params=None):
        self._id += 1
        self.ws.send_text(json.dumps({"id": self._id, "method": method, "params": params or {}}))

    def _listen(self):
        while not self._stop.is_set() and self.ws:
            try:
                msg = json.loads(self.ws.recv_text())
            except Exception:
                break
            if msg.get("method") == "Browser.downloadWillBegin" and self.policy:
                p = msg.get("params") or {}
                url = p.get("url", "")
                fname = p.get("suggestedFilename", "")
                guid = p.get("guid", "")
                verdict = self.policy.validate_download(url, fname)
                allow = verdict == "allow"
                if verdict == "ask" and self.approval_cb:
                    allow = bool(self.approval_cb("download", f"{fname} ({url})", self.policy.target_key(url)))
                if not allow:
                    self.blocked_downloads.append({"url": url, "filename": fname, "guid": guid})
                    try:
                        self._call("Browser.cancelDownload", {"guid": guid})
                    except Exception:
                        pass

    def close(self):
        self._stop.set()
        if self.ws:
            self.ws.close()
            self.ws = None
