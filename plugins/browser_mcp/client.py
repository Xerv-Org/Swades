import glob
import json
import os
import queue
import re
import shlex
import shutil
import signal
import subprocess
import threading
import time
from collections import deque
from pathlib import Path


class McpError(Exception):
    pass


def find_chrome_executable(explicit=""):
    if explicit and Path(explicit).is_file():
        return explicit
    for name in ("google-chrome", "chromium", "chromium-browser", "chrome"):
        found = shutil.which(name)
        if found:
            return found
    patterns = (
        str(Path.home() / ".cache/ms-playwright/chromium-*/chrome-linux*/chrome"),
        str(Path.home() / ".cache/ms-playwright/chromium-*/chrome-mac*/Google Chrome for Testing.app/Contents/MacOS/Google Chrome for Testing"),
    )
    for pat in patterns:
        matches = sorted(glob.glob(pat), reverse=True)
        for m in matches:
            if Path(m).is_file():
                return m
    return ""


def build_mcp_command(env_get, profile_dir, debug_port=0):
    override = env_get("CHROME_DEVTOOLS_MCP_CMD") or ""
    if override:
        return shlex.split(override)
    cmd = [
        "npx",
        "-y",
        "chrome-devtools-mcp@latest",
        "--no-usage-statistics",
        "--no-performance-crux",
        "--chromeArg=--mute-audio",
    ]
    if (env_get("WEB_NO_SANDBOX") or "1").lower() in ("1", "true", "yes", "on"):
        cmd.append("--chromeArg=--no-sandbox")
    if debug_port:
        cmd.append(f"--chromeArg=--remote-debugging-port={int(debug_port)}")
    browser_url = env_get("WEB_CDP") or ""
    auto_connect = (env_get("WEB_AUTO_CONNECT") or "0").lower() in ("1", "true", "yes", "on")
    if browser_url:
        cmd.extend(["--browserUrl", browser_url])
    elif auto_connect:
        cmd.append("--autoConnect")
    else:
        exe = find_chrome_executable(env_get("CHROME_PATH") or "")
        if exe:
            cmd.extend(["--executablePath", exe])
        headless = (env_get("WEB_HEADLESS") or ("0" if env_get("DISPLAY") else "1")).lower() in ("1", "true", "yes", "on")
        if headless:
            cmd.append("--headless")
        isolated = (env_get("WEB_ISOLATED") or "0").lower() in ("1", "true", "yes", "on")
        if isolated:
            cmd.append("--isolated")
        elif profile_dir:
            Path(profile_dir).mkdir(parents=True, exist_ok=True)
            cmd.extend(["--userDataDir", str(profile_dir)])
    if (env_get("WEB_VISION") or "1").lower() in ("1", "true", "yes", "on"):
        cmd.append("--experimentalVision")
    if (env_get("WEB_MEMORY") or "0").lower() in ("1", "true", "yes", "on"):
        cmd.append("--memoryDebugging")
    return cmd


class McpClient:
    def __init__(self, command, env=None, timeout=45.0):
        self.command = list(command)
        self.timeout = float(timeout)
        self.lines = queue.Queue()
        self.stderr_tail = deque(maxlen=100)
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
            raise McpError(f"cannot start chrome-devtools-mcp: {exc}")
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
            raise McpError("mcp server is not running")
        try:
            self.proc.stdin.write(json.dumps(msg) + "\n")
            self.proc.stdin.flush()
        except (OSError, ValueError):
            raise McpError("mcp server closed stdin")

    def notify(self, method, params=None):
        msg = {"jsonrpc": "2.0", "method": method}
        if params is not None:
            msg["params"] = params
        self._send(msg)

    def request(self, method, params=None, timeout=None):
        wait = self.timeout if timeout is None else float(timeout)
        with self.lock:
            self.count += 1
            ident = self.count
            self._send({"jsonrpc": "2.0", "id": ident, "method": method, "params": params or {}})
            deadline = time.monotonic() + wait
            while True:
                left = deadline - time.monotonic()
                if left <= 0:
                    raise McpError(f"mcp timed out on {method}")
                try:
                    line = self.lines.get(timeout=left)
                except queue.Empty:
                    raise McpError(f"mcp timed out on {method}")
                if line is None:
                    tail = " | ".join(list(self.stderr_tail)[-5:])
                    raise McpError(f"mcp server exited ({tail})" if tail else "mcp server exited")
                try:
                    msg = json.loads(line)
                except ValueError:
                    continue
                if not isinstance(msg, dict):
                    continue
                if msg.get("id") == ident and ("result" in msg or "error" in msg):
                    if "error" in msg:
                        err = msg["error"] or {}
                        raise McpError(err.get("message", "mcp error"))
                    return msg["result"] or {}
                if "id" in msg and "method" in msg:
                    ans = {"result": {}} if msg["method"] == "ping" else {"error": {"code": -32601, "message": "method not found"}}
                    self._send({"jsonrpc": "2.0", "id": msg["id"], **ans})

    def initialize(self):
        self.request(
            "initialize",
            {
                "protocolVersion": "2024-11-05",
                "capabilities": {},
                "clientInfo": {"name": "swades-browser", "version": "1.0"},
            },
        )
        self.notify("notifications/initialized")
        cursor = None
        for _ in range(20):
            res = self.request("tools/list", {"cursor": cursor} if cursor else {})
            for item in res.get("tools") or []:
                if isinstance(item, dict) and item.get("name"):
                    self.tools[item["name"]] = item
            cursor = res.get("nextCursor")
            if not cursor:
                break
        return self.tools

    def call_tool(self, name, arguments=None, timeout=None):
        res = self.request("tools/call", {"name": name, "arguments": arguments or {}}, timeout=timeout)
        texts, images = [], []
        for part in res.get("content") or []:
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
            raise McpError(text or f"{name} failed")
        return {"text": text, "images": images, "structured": res.get("structuredContent"), "raw": res}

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
                self.proc.wait(5)
            except subprocess.TimeoutExpired:
                self._stop(getattr(signal, "SIGKILL", signal.SIGTERM))
                self.proc.wait()


def _parse_pages(res):
    structured = res.get("structured")
    if isinstance(structured, dict) and isinstance(structured.get("pages"), list):
        return structured["pages"]
    pages = []
    for line in (res.get("text") or "").splitlines():
        m = re.match(r"^\s*(\d+)\s*:\s*(.+)$", line)
        if m:
            pid = int(m.group(1))
            rest = m.group(2).strip()
            selected = "[selected]" in rest
            um = re.search(r"((?:https?|about|data|blob|file):[^\s\)\]]+)", rest)
            url = um.group(1) if um else rest.replace("[selected]", "").strip().split()[0]
            pages.append({"id": pid, "url": url, "selected": selected})
    return pages


class TabPool:
    def __init__(self, client):
        self.client = client
        self.pool_lock = threading.Lock()
        self.page_locks = {}
        self.owned_pages = set()
        self.selected_page_id = None

    def lock_for(self, page_id):
        with self.pool_lock:
            if page_id not in self.page_locks:
                self.page_locks[page_id] = threading.Lock()
            return self.page_locks[page_id]

    def list_pages(self):
        res = self.client.call_tool("list_pages", {})
        pages = _parse_pages(res)
        for p in pages:
            if p.get("selected"):
                self.selected_page_id = p.get("id")
        return pages

    def new_page(self, url="about:blank", background=True):
        args = {"url": url, "background": bool(background)}
        with self.pool_lock:
            res = self.client.call_tool("new_page", args)
            pages = _parse_pages(res)
            if not pages:
                pages = _parse_pages(self.client.call_tool("list_pages", {}))
            pid = None
            for p in pages:
                if p.get("url") == url and p.get("id") not in self.owned_pages:
                    pid = p.get("id")
                    break
            if pid is None and pages:
                for p in reversed(pages):
                    if p.get("id") not in self.owned_pages:
                        pid = p.get("id")
                        break
            if pid is None and pages:
                pid = pages[-1].get("id")
            if pid is not None:
                self.owned_pages.add(pid)
                self.selected_page_id = pid
            return pid, res

    def select_page(self, page_id, bring_to_front=False):
        res = self.client.call_tool("select_page", {"pageId": int(page_id), "bringToFront": bool(bring_to_front)})
        with self.pool_lock:
            self.selected_page_id = int(page_id)
        return res

    def close_page(self, page_id):
        pages = self.list_pages()
        if len(pages) <= 1:
            raise McpError("cannot close the last open page")
        res = self.client.call_tool("close_page", {"pageId": int(page_id)})
        with self.pool_lock:
            self.owned_pages.discard(int(page_id))
            self.page_locks.pop(int(page_id), None)
        return res

    def call_on_page(self, page_id, tool_name, arguments=None, timeout=None):
        args = dict(arguments or {})
        if page_id is not None:
            args["pageId"] = int(page_id)
        with self.lock_for(page_id):
            return self.client.call_tool(tool_name, args, timeout=timeout)
