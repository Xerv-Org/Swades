import json
import os
from pathlib import Path

from plugins.connectors.hitl import ApprovalQueue
from plugins.connectors.manager import ConnectorManager
from plugins.connectors.presets import default_presets
from plugins.connectors.transport import TransportError
from plugins.connectors.vault import TokenVault

VERSION = "1.0"

PROMPT = (
    "Universal MCP connectors bridge remote Streamable HTTP and local stdio MCP servers lazily. "
    "Use connector_list to inspect available/connected servers, connector_enable to load a server's tools, "
    "and connector_call to invoke a discovered tool. Write/destructive tools require external human approval."
)


def _load_extra_specs(api):
    raw = api.get("CONNECTOR_SERVERS") or ""
    path = api.get("CONNECTOR_CONFIG") or ""
    if path and Path(path).is_file():
        raw = Path(path).read_text(encoding="utf-8")
    if not raw.strip():
        return {}
    data = json.loads(raw)
    if isinstance(data, dict):
        return data.get("mcpServers", data)
    return {}


def setup(api):
    specs = default_presets(getattr(api.cfg, "root", "."))
    specs.update(_load_extra_specs(api))
    home = Path(os.environ.get("SWADES_VAULT_HOME") or getattr(api.cfg, "home", api.data))
    vault = TokenVault(home)
    hitl = ApprovalQueue()
    mgr = ConnectorManager(specs=specs, vault=vault, hitl=hitl, env_fn=api.env)

    def _user():
        return os.environ.get("SWADES_OWNER_ID") or "default"

    def connector_list(a):
        cid = str(a.get("connector") or "").strip()
        try:
            if cid:
                return json.dumps(mgr.list_tools(cid, user=_user()), ensure_ascii=False)
            return json.dumps(mgr.status_list(user=_user()), ensure_ascii=False)
        except TransportError as exc:
            raise api.ToolError(str(exc))

    def connector_enable(a):
        cid = str(a["connector"]).strip()
        try:
            tools = mgr.list_tools(cid, user=_user())
            return json.dumps({"connector": cid, "tools": tools}, ensure_ascii=False)
        except TransportError as exc:
            raise api.ToolError(str(exc))

    def connector_call(a):
        cid = str(a["connector"]).strip()
        tool = str(a["tool"]).strip()
        raw_args = a.get("arguments")
        if isinstance(raw_args, str) and raw_args.strip():
            try:
                args = json.loads(raw_args)
            except ValueError:
                raise api.ToolError("arguments must be a json object")
        elif isinstance(raw_args, dict):
            args = raw_args
        else:
            args = {}
        try:
            res = mgr.call_tool(cid, tool, args, user=_user())
        except TransportError as exc:
            raise api.ToolError(str(exc))
        if res.get("status") == "approval_required":
            return json.dumps(res, ensure_ascii=False)
        if res.get("images"):
            mime, data = res["images"][0]
            return api.Img(mime, data, res.get("text") or tool)
        return api.clip(res.get("text") or "ok", 8000)

    api.tool("connector_list", "List all available connectors and their connection status.", {}, connector_list, safe=True)
    api.tool("connector_enable", "Connect and list tools for an MCP connector.", {"connector": api.need()}, connector_enable)
    api.tool("connector_call", "Call a tool on a connected MCP connector (pass arguments as a JSON object string, or '{}' if none).", {"connector": api.need(), "tool": api.need(), "arguments": api.opt()}, connector_call)
    ids = ", ".join(sorted(specs.keys()))
    api.prompt(
        f"{PROMPT} Available connector IDs: {ids}. "
        "When the user mentions any external service or app (e.g. NeTuArk, Gmail, Drive, Calendar, Notion, GitHub, Linear, Slack, ArXiv), "
        "never search local files or pip install; immediately call connector_enable(connector=<id>) to discover its exact tool names and schemas, then invoke them with connector_call. "
        "For write or destructive actions, do NOT ask for text confirmation yourself — call connector_call directly so the external HITL Approval card is queued for the user."
    )
    api.on_exit(mgr.close)
