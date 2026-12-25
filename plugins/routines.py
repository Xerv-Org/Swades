import json
import os
from pathlib import Path

from engine.routines import RoutineError, RoutineStore
from engine.workspaces import WorkspaceError, WorkspaceStore

VERSION = "1.0"

PROMPT = (
    "NEVER use time.sleep() or shell sleep for delays, timers, or reminders. "
    "Whenever the user asks to run, check, or say something after a delay ('in 30s', 'after 15s', 'after 5m', 'tomorrow at 9am') "
    "ALWAYS set trigger_mode='once' with delay_seconds (e.g. 15 or 30) and call schedule_routine directly right now. "
    "For recurring schedules ('every morning at 8am', 'every 5 minutes') set trigger_mode='cron' or 'interval'. "
    "If the user says 'in a new chat/space', set target_mode='new_space'. "
    "If the user says 'only tell me if...', set notify_mode='on_change' and instruct the scheduled prompt to reply '[SILENT]' when nothing requires attention. "
    "When scheduling a code-editing or test-fixing routine inside a Git repository, set git_isolation='worktree' so you never touch the developer's active branch. "
    "Never tell the user to run schedule_routine manually."
)


def setup(api):
    def schedule_routine(a):
        eh = os.environ.get("SWADES_ENGINE_HOME") or ""
        oid = os.environ.get("SWADES_OWNER_ID") or "default"
        wid = os.environ.get("SWADES_WORKSPACE_ID") or ""
        if not eh or not wid:
            raise api.ToolError("routine scheduling requires unified engine workspace context")
        ws_store = WorkspaceStore(Path(__file__).resolve().parent.parent, engine_home=eh)
        rt_store = RoutineStore(ws_store, runner=None)
        tm = str(a.get("trigger_mode") or a.get("trigger_type") or "once").strip().lower()
        payload = {
            "name": str(a.get("name") or "Scheduled Check").strip(),
            "trigger_mode": tm,
            "prompt": str(a["prompt"]).strip(),
            "target_mode": str(a.get("target_mode") or "same_space").strip().lower(),
            "notify_mode": str(a.get("notify_mode") or "always").strip().lower(),
            "git_isolation": str(a.get("git_isolation") or "none").strip().lower(),
            "origin": "agent",
            "spawn_depth": int(os.environ.get("SWADES_ROUTINE_DEPTH") or "0"),
        }
        if a.get("target_workspace_id"):
            payload["target_workspace_id"] = str(a["target_workspace_id"]).strip()
        if a.get("after_routine_id"):
            payload["after_routine_id"] = str(a["after_routine_id"]).strip()
        if tm == "cron":
            payload["cron"] = str(a.get("cron") or a.get("schedule") or "0 8 * * *").strip()
        elif tm == "interval":
            raw_iv = a.get("interval_seconds") or a.get("interval_sec") or a.get("schedule") or "300"
            try:
                payload["interval_sec"] = int(str(raw_iv).strip())
            except ValueError:
                raise api.ToolError("interval_seconds must be integer seconds")
        elif tm == "once":
            raw_ds = a.get("delay_seconds") or a.get("schedule") or "30"
            try:
                payload["delay_seconds"] = int(str(raw_ds).strip())
            except ValueError:
                raise api.ToolError("delay_seconds must be integer seconds")
        try:
            rec = rt_store.create(oid, wid, payload)
        except (RoutineError, WorkspaceError) as exc:
            raise api.ToolError(exc.message)
        return json.dumps({
            "ok": True,
            "id": rec["id"],
            "trigger_mode": rec.get("trigger_mode", tm),
            "target_mode": rec.get("target_mode", "same_space"),
            "notify_mode": rec.get("notify_mode", "always"),
            "next_run_at": rec.get("next_run_at"),
            "routine": rec,
        })

    def list_routines(_a):
        eh = os.environ.get("SWADES_ENGINE_HOME") or ""
        oid = os.environ.get("SWADES_OWNER_ID") or "default"
        wid = os.environ.get("SWADES_WORKSPACE_ID") or ""
        if not eh or not wid:
            return json.dumps({"routines": []})
        ws_store = WorkspaceStore(Path(__file__).resolve().parent.parent, engine_home=eh)
        rt_store = RoutineStore(ws_store, runner=None)
        return json.dumps({"routines": rt_store.list_for_workspace(oid, wid)})

    api.tool(
        "list_routines",
        "List all scheduled routines currently active in this workspace.",
        {},
        list_routines,
    )
    api.tool(
        "schedule_routine",
        "Schedule a task to run once after a delay, on a recurring cron/interval, via webhook, or after another routine.",
        {
            "name": api.need(),
            "trigger_mode": api.need(),
            "prompt": api.need(),
            "delay_seconds": api.opt("integer"),
            "cron": api.opt(),
            "interval_seconds": api.opt("integer"),
            "after_routine_id": api.opt(),
            "target_mode": api.opt(),
            "target_workspace_id": api.opt(),
            "notify_mode": api.opt(),
            "git_isolation": api.opt(),
        },
        schedule_routine,
    )
    api.prompt(PROMPT)
