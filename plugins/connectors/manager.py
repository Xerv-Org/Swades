import json
import threading

from plugins.connectors.transport import StdioTransport, StreamableHttpTransport, TransportError


class ConnectorManager:
    def __init__(self, specs=None, vault=None, hitl=None, env_fn=None):
        self.specs = dict(specs or {})
        self.vault = vault
        self.hitl = hitl
        self.env_fn = env_fn
        self.sessions = {}
        self.enabled = set()
        self.errors = {}
        self.lock = threading.Lock()

    def register(self, cid, spec):
        with self.lock:
            self.specs[str(cid)] = dict(spec)

    def _build_transport(self, cid, spec, user="default"):
        kind = spec.get("transport") or ("http" if spec.get("url") else "stdio")
        if self.vault and spec.get("oauth", {}).get("token_url"):
            cred = self.vault.ensure_fresh(
                user,
                cid,
                token_url=spec["oauth"]["token_url"],
                client_id=spec["oauth"].get("client_id", ""),
                client_secret=spec["oauth"].get("client_secret", ""),
            )
        else:
            cred = self.vault.get_secret(user, cid) if self.vault else {}
        if spec.get("auth_required") and not cred:
            raise TransportError("disconnected: missing credentials")
        if kind == "http":
            headers = dict(spec.get("headers") or {})
            token = cred.get("access_token") or cred.get("api_key") or cred.get("token") or ""
            if token:
                prefix = spec.get("auth_prefix", "Bearer ")
                headers[spec.get("auth_header", "Authorization")] = f"{prefix}{token}"
            return StreamableHttpTransport(spec["url"], headers=headers, timeout=float(spec.get("timeout", 30.0)))
        cmd = [str(spec["command"]), *[str(x) for x in spec.get("args", [])]]
        env = dict(self.env_fn() if self.env_fn else {})
        for k, v in (spec.get("env") or {}).items():
            env[str(k)] = str(v)
        for k, v in cred.items():
            if isinstance(v, str) and k.isupper():
                env[k] = v
        if spec.get("token_env") and (cred.get("api_key") or cred.get("access_token")):
            env[spec["token_env"]] = cred.get("api_key") or cred.get("access_token")
        return StdioTransport(cmd, env=env, timeout=float(spec.get("timeout", 30.0)))

    def connect(self, cid, user="default"):
        cid = str(cid)
        if cid not in self.specs:
            raise TransportError(f"unknown connector {cid}")
        with self.lock:
            if cid in self.sessions:
                self.enabled.add(cid)
                return self.sessions[cid]
        spec = self.specs[cid]
        tr = self._build_transport(cid, spec, user=user)
        try:
            tr.initialize()
        except Exception as exc:
            tr.close()
            with self.lock:
                self.errors[cid] = str(exc)
            raise
        with self.lock:
            self.sessions[cid] = tr
            self.enabled.add(cid)
            self.errors.pop(cid, None)
        return tr

    def disconnect(self, cid):
        cid = str(cid)
        with self.lock:
            self.enabled.discard(cid)
            tr = self.sessions.pop(cid, None)
        if tr:
            tr.close()

    def status_list(self, user="default"):
        out = []
        for cid, spec in sorted(self.specs.items()):
            tr = self.sessions.get(cid)
            has_cred = bool(self.vault.get_secret(user, cid)) if self.vault else False
            if tr is not None:
                st = "connected"
            elif spec.get("auth_required") and not has_cred:
                st = "disconnected"
            elif cid in self.errors:
                st = "error"
            else:
                st = "ready"
            out.append({
                "id": cid,
                "name": spec.get("name", cid),
                "category": spec.get("category", "general"),
                "transport": spec.get("transport") or ("http" if spec.get("url") else "stdio"),
                "status": st,
                "connected": bool(tr is not None or has_cred),
                "auth_type": spec.get("auth_type", "none"),
                "tools": len(tr.tools) if tr else 0,
                "error": self.errors.get(cid, ""),
            })
        return out

    def list_tools(self, cid="", user="default"):
        if cid:
            tr = self.connect(cid, user=user)
            return [{"connector": cid, "name": n, "description": t.get("description", ""), "annotations": t.get("annotations") or {}, "inputSchema": t.get("inputSchema") or {}} for n, t in sorted(tr.tools.items())]
        rows = []
        for active_id in sorted(self.enabled):
            tr = self.sessions.get(active_id)
            if tr:
                for n, t in sorted(tr.tools.items()):
                    rows.append({"connector": active_id, "name": n, "description": t.get("description", ""), "annotations": t.get("annotations") or {}})
        return rows

    def call_tool(self, cid, tool_name, arguments=None, user="default"):
        tr = self.connect(cid, user=user)
        tool_meta = tr.tools.get(tool_name)
        if tool_meta is None:
            raise TransportError(f"unknown tool {tool_name} on {cid}")
        args = dict(arguments or {})
        blocked = self.specs[cid].get("blocked_paths") or ()
        if blocked:
            blob = json.dumps(args).lower()
            for pat in blocked:
                if pat.lower() in blob:
                    raise TransportError(f"blocked sensitive path pattern: {pat}")
        if self.hitl:
            allowed, pending_id = self.hitl.check_or_queue(cid, tool_name, tool_meta, args, user=user)
            if not allowed:
                return {"status": "approval_required", "action_id": pending_id, "connector": cid, "tool": tool_name, "arguments": args}
        res = tr.call_tool(tool_name, args)
        return {"status": "ok", **res}

    def close(self):
        with self.lock:
            items = list(self.sessions.values())
            self.sessions.clear()
            self.enabled.clear()
        for tr in items:
            tr.close()
