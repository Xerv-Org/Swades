import json
import os
from pathlib import Path

from engine.routines import RoutineError, RoutineStore
from engine.workspaces import WorkspaceError, WorkspaceStore

VERSION = "1.0"

PROMPT = (
    "NEVER use time.sleep() or shell sleep for delays, timers, or reminders. "
    "Whenever the user asks to run, check, or type something after a delay, in N seconds/minutes, or on a recurring schedule "
    "(e.g. 'every morning at 8am' -> trigger_type='cron', schedule='0 8 * * *'; "
    "'every 5 minutes' -> trigger_type='interval', schedule='300'; "
    "'after 30s ...' -> trigger_type='interval', schedule='30'), ALWAYS call schedule_routine directly right now. "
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
        tt = str(a.get("trigger_type") or "cron").strip().lower()
        payload = {
            "name": str(a.get("name") or "Scheduled Check").strip(),
            "trigger_type": tt,
            "prompt": str(a["prompt"]).strip(),
        }
        if tt == "cron":
            payload["cron"] = str(a.get("schedule") or "0 8 * * *").strip()
        elif tt == "interval":
            try:
                payload["interval_sec"] = int(str(a.get("schedule") or "300").strip())
            except ValueError:
                raise api.ToolError("interval schedule must be integer seconds")
        try:
            rec = rt_store.create(oid, wid, payload)
        except (RoutineError, WorkspaceError) as exc:
            raise api.ToolError(exc.message)
        return json.dumps({"ok": True, "id": rec["id"], "trigger_type": rec["trigger_type"], "next_run_at": rec.get("next_run_at")})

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
        "Schedule a task to run after a delay or on a recurring interval/cron (always use instead of time.sleep or shell sleep).",
        {
            "name": api.need(),
            "trigger_type": api.need(),
            "schedule": api.need(),
            "prompt": api.need(),
        },
        schedule_routine,
    )
    api.prompt(PROMPT)
