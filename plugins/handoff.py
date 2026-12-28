import io
import json
import os
from contextlib import redirect_stdout
from pathlib import Path

VERSION = "1.0"

PROMPT = (
    "You have the built-in `handoff` tool for syncing the user's local PC workspace with their remote/phone Swades server. "
    "Whenever the user says 'handoff ...', 'push', 'pull <name/id>', 'sync', 'abort', or 'resolve' "
    "(including follow-up turns like 'pull web_demo_pc' or 'pull the web demo pc' referring to a workspace from `handoff(action='list')`), "
    "ALWAYS call `handoff(action=...)` directly — NEVER use `web_search`, NEVER start a local server, NEVER ask for a Git remote URL, and NEVER create `handoff_cli.py`. "
    "If they name a workspace (e.g. 'web_demo_pc') instead of its ID, call `handoff(action='list')` first if needed, then `handoff(action='pull', workspace_id=...)`. "
    "After calling `handoff`, relay the exact URL or concise next step."
)


def _root_dir():
    return str(Path(os.environ.get("AGENT_ROOT") or os.getcwd()).resolve())


def _guard_local_pc(api):
    if os.environ.get("SWADES_ENGINE_HOME") and not os.environ.get("SWADES_ALLOW_SERVER_HANDOFF"):
        raise api.ToolError("Handoff syncs a local PC workspace to a remote server; you are already running inside the server daemon.")


def _run_cli(api, fn, *args, **kwargs):
    _guard_local_pc(api)
    buf = io.StringIO()
    try:
        with redirect_stdout(buf):
            res = fn(*args, **kwargs)
    except Exception as exc:
        msg = str(exc)
        if "Not paired" in msg or "remote.json" in msg:
            raise api.ToolError(f"{msg} Next: run `/login` in TUI (or `python3 main.py login`) to pair with your server.")
        raise api.ToolError(msg)
    return res, buf.getvalue().strip()


def setup(api):
    def handoff(a):
        import handoff_cli as hc
        act = str(a.get("action") or "status").strip().lower()
        root = _root_dir()
        if act == "list":
            res, out = _run_cli(api, hc.cmd_list)
            return json.dumps({"workspaces": res, "output": out}, ensure_ascii=False)
        if act == "status":
            res, out = _run_cli(api, hc.cmd_status, root)
            return json.dumps({"status": res, "output": out}, ensure_ascii=False)
        if act == "push":
            name = str(a.get("name") or "").strip()
            state_dir = os.environ.get("AGENT_HOME") or None
            res, out = _run_cli(api, hc.cmd_push, root, name=name, state_dir=state_dir)
            return json.dumps({"pushed": res, "output": out}, ensure_ascii=False)
        if act == "pull":
            wid = str(a.get("workspace_id") or "").strip() or None
            strategy = str(a.get("strategy") or "safe").strip().lower()
            res, out = _run_cli(
                api,
                hc.cmd_pull,
                root,
                strategy=strategy,
                keep_remote=bool(a.get("keep_remote", False)),
                ack_wipe_on_conflict=bool(a.get("ack_wipe_on_conflict", False)),
                workspace_id=wid,
            )
            return json.dumps({"pulled": res, "output": out}, ensure_ascii=False)
        if act == "abort":
            res, out = _run_cli(api, hc.cmd_abort, root)
            return json.dumps({"aborted": res, "output": out}, ensure_ascii=False)
        if act == "resolve":
            choice = str(a.get("choice") or "keep-local").strip().lower()
            res, out = _run_cli(api, hc.cmd_resolve, root, choice=choice)
            return json.dumps({"resolved": res, "output": out}, ensure_ascii=False)
        raise api.ToolError(f"unknown handoff action: {act}")

    api.tool(
        "handoff",
        "Sync local PC workspace with paired remote/phone Swades server (action: list, status, push, pull, abort, resolve).",
        {
            "action": api.need("string"),
            "workspace_id": api.opt("string"),
            "choice": api.opt("string"),
            "name": api.opt("string"),
            "strategy": api.opt("string"),
            "keep_remote": api.opt("boolean"),
            "ack_wipe_on_conflict": api.opt("boolean"),
        },
        handoff,
    )
    api.prompt(PROMPT)
