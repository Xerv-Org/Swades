import json
import os
import queue
import signal
import subprocess
import threading
import time
import urllib.error
import urllib.request
from collections import deque


class TransportError(Exception):
    pass


def _parse_sse_json(raw):
    msgs = []
    data_lines = []
    for line in raw.splitlines():
        if line.startswith("data:"):
            data_lines.append(line[5:].lstrip())
        elif not line.strip() and data_lines:
            payload = "\n".join(data_lines).strip()
            data_lines = []
            if payload and payload != "[DONE]":
                try:
                    msgs.append(json.loads(payload))
                except ValueError:
                    pass
    if data_lines:
        payload = "\n".join(data_lines).strip()
        if payload and payload != "[DONE]":
            try:
                msgs.append(json.loads(payload))
            except ValueError:
                pass
    return msgs


class StreamableHttpTransport:
    def __init__(self, url, headers=None, timeout=30.0, protocol_version="2025-06-18"):
        self.url = str(url).strip()
        self.headers = dict(headers or {})
        self.timeout = float(timeout)
        self.protocol_version = protocol_version
        self.session_id = ""
        self.count = 0
        self.lock = threading.Lock()
        self.tools = {}

    def _post(self, payload):
        hdrs = {
            "Content-Type": "application/json",
            "Accept": "application/json, text/event-stream",
            "MCP-Protocol-Version": self.protocol_version,
            "User-Agent": "swades-connectors/1.0",
            **self.headers,
        }
        if self.session_id:
            hdrs["Mcp-Session-Id"] = self.session_id
        data = json.dumps(payload).encode("utf-8")
        req = urllib.request.Request(self.url, data=data, headers=hdrs, method="POST")
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                sid = resp.headers.get("Mcp-Session-Id") or resp.headers.get("mcp-session-id")
                if sid:
                    self.session_id = sid.strip()
                ct = (resp.headers.get("Content-Type") or "").lower()
                raw = resp.read().decode("utf-8", "replace")
                return resp.status, ct, raw
        except urllib.error.HTTPError as exc:
            body = exc.read().decode("utf-8", "replace")[:300]
            raise TransportError(f"HTTP {exc.code}: {body}")
        except OSError as exc:
            raise TransportError(f"http failed: {exc}")

    def notify(self, method, params=None):
        msg = {"jsonrpc": "2.0", "method": method}
        if params is not None:
            msg["params"] = params
        try:
            self._post(msg)
        except TransportError:
            pass

    def request(self, method, params=None):
        with self.lock:
            self.count += 1
            ident = self.count
            _, ct, raw = self._post({"jsonrpc": "2.0", "id": ident, "method": method, "params": params or {}})
        if not raw.strip():
            return {}
        if "text/event-stream" in ct:
            msgs = _parse_sse_json(raw)
            msg = next((m for m in msgs if isinstance(m, dict) and m.get("id") == ident), msgs[-1] if msgs else {})
        else:
            try:
                msg = json.loads(raw)
            except ValueError as exc:
                raise TransportError(f"invalid json from {self.url}: {exc}")
        if not isinstance(msg, dict):
            raise TransportError("unexpected mcp response shape")
        if "error" in msg and msg["error"] is not None:
            err = msg["error"]
            raise TransportError(err.get("message", str(err)) if isinstance(err, dict) else str(err))
        return msg.get("result") or {}

    def initialize(self):
        res = self.request(
            "initialize",
            {
                "protocolVersion": self.protocol_version,
                "capabilities": {},
                "clientInfo": {"name": "swades-connectors", "version": "1.0"},
            },
        )
        if isinstance(res, dict) and res.get("protocolVersion"):
            self.protocol_version = str(res["protocolVersion"])
        self.notify("notifications/initialized")
        self.tools = {}
        cursor = None
        for _ in range(20):
            listed = self.request("tools/list", {"cursor": cursor} if cursor else {})
            for item in listed.get("tools") or []:
                if isinstance(item, dict) and item.get("name"):
                    self.tools[item["name"]] = item
            cursor = listed.get("nextCursor")
            if not cursor:
                break
        return self.tools

    def call_tool(self, name, arguments=None):
        res = self.request("tools/call", {"name": name, "arguments": arguments or {}})
        return _format_tool_result(name, res)

    def close(self):
        self.session_id = ""


class StdioTransport:
    def __init__(self, command, env=None, timeout=30.0):
        self.command = list(command)
        self.timeout = float(timeout)
        self.lines = queue.Queue()
        self.stderr_tail = deque(maxlen=50)
        self.lock = threading.Lock()
        self.count = 0
        self.closed = False
        self.tools = {}
        try:
            self.proc = subprocess.Popen(
                self.command,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                bufsize=1,
                env=env,
                start_new_session=True,
            )
        except OSError as exc:
            raise TransportError(f"cannot start mcp command: {exc}")
        threading.Thread(target=self._pump_stdout, daemon=True).start()
        threading.Thread(target=self._pump_stderr, daemon=True).start()

    def _pump_stdout(self):
        try:
            for line in self.proc.stdout:
                self.lines.put(line)
        except (OSError, ValueError):
            pass
        finally:
            self.lines.put(None)

    def _pump_stderr(self):
        try:
            for line in self.proc.stderr:
                self.stderr_tail.append(line.rstrip("\r\n"))
        except (OSError, ValueError):
            pass

    def _send(self, msg):
        if self.closed or self.proc.poll() is not None:
            raise TransportError("stdio mcp server is not running")
        try:
            self.proc.stdin.write(json.dumps(msg) + "\n")
            self.proc.stdin.flush()
        except (OSError, ValueError):
            raise TransportError("stdio mcp server closed stdin")

    def notify(self, method, params=None):
        msg = {"jsonrpc": "2.0", "method": method}
        if params is not None:
            msg["params"] = params
        self._send(msg)

    def request(self, method, params=None):
        with self.lock:
            self.count += 1
            ident = self.count
            self._send({"jsonrpc": "2.0", "id": ident, "method": method, "params": params or {}})
            deadline = time.monotonic() + self.timeout
            while True:
                left = deadline - time.monotonic()
                if left <= 0:
                    raise TransportError(f"stdio mcp timed out on {method}")
                try:
                    line = self.lines.get(timeout=left)
                except queue.Empty:
                    raise TransportError(f"stdio mcp timed out on {method}")
                if line is None:
                    tail = " | ".join(list(self.stderr_tail)[-4:])
                    raise TransportError(f"stdio mcp exited ({tail})" if tail else "stdio mcp exited")
                try:
                    msg = json.loads(line)
                except ValueError:
                    continue
                if not isinstance(msg, dict):
                    continue
                if msg.get("id") == ident and ("result" in msg or "error" in msg):
                    if "error" in msg and msg["error"] is not None:
                        err = msg["error"]
                        raise TransportError(err.get("message", str(err)) if isinstance(err, dict) else str(err))
                    return msg.get("result") or {}
                if "id" in msg and "method" in msg:
                    ans = {"result": {}} if msg["method"] == "ping" else {"error": {"code": -32601, "message": "method not found"}}
                    self._send({"jsonrpc": "2.0", "id": msg["id"], **ans})

    def initialize(self):
        self.request(
            "initialize",
            {
                "protocolVersion": "2025-06-18",
                "capabilities": {},
                "clientInfo": {"name": "swades-connectors", "version": "1.0"},
            },
        )
        self.notify("notifications/initialized")
        self.tools = {}
        cursor = None
        for _ in range(20):
            listed = self.request("tools/list", {"cursor": cursor} if cursor else {})
            for item in listed.get("tools") or []:
                if isinstance(item, dict) and item.get("name"):
                    self.tools[item["name"]] = item
            cursor = listed.get("nextCursor")
            if not cursor:
                break
        return self.tools

    def call_tool(self, name, arguments=None):
        res = self.request("tools/call", {"name": name, "arguments": arguments or {}})
        return _format_tool_result(name, res)

    def _stop(self, sig):
        try:
            if os.name == "posix":
                os.killpg(self.proc.pid, sig)
            elif sig == signal.SIGTERM:
                self.proc.terminate()
            else:
                self.proc.kill()
        except (ProcessLookupError, PermissionError):
            pass

    def close(self):
        if self.closed:
            return
        self.closed = True
        for stream in (self.proc.stdin, self.proc.stdout, self.proc.stderr):
            try:
                if stream:
                    stream.close()
            except (OSError, ValueError):
                pass
        if self.proc.poll() is None:
            self._stop(signal.SIGTERM)
            try:
                self.proc.wait(3)
            except subprocess.TimeoutExpired:
                self._stop(getattr(signal, "SIGKILL", signal.SIGTERM))
                self.proc.wait()


def _format_tool_result(name, res):
    texts, images = [], []
    for part in res.get("content") or []:
        if not isinstance(part, dict):
            continue
        kind = part.get("type")
        if kind == "text":
            texts.append(str(part.get("text", "")))
        elif kind == "image":
            mime = str(part.get("mimeType") or "image/png")
            data = str(part.get("data") or "")
            if data:
                images.append((mime, data))
        elif kind == "resource":
            texts.append(json.dumps(part.get("resource") or {}))
    text = "\n".join(texts).strip()
    if res.get("isError"):
        raise TransportError(text or f"{name} failed")
    return {"text": text or "ok", "images": images, "structured": res.get("structuredContent")}
