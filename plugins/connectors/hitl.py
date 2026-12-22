import re
import threading
import time
import uuid

_WRITE_RE = re.compile(
    r"(?:^|_)(?:send|delete|remove|create|post|update|write|put|patch|toggle|reply|drop|insert|append|clear|set|edit|modify)(?:_|$)",
    re.I,
)


def classify_tool(tool_name, tool_meta):
    ann = (tool_meta or {}).get("annotations")
    if isinstance(ann, dict) and "readOnlyHint" in ann:
        if ann.get("readOnlyHint") is True and ann.get("destructiveHint") is not True:
            return "read"
        return "destructive" if ann.get("destructiveHint", True) else "write"
    if _WRITE_RE.search(str(tool_name or "")):
        return "write"
    if any(str(tool_name or "").lower().startswith(p) for p in ("get_", "list_", "search_", "read_", "fetch_", "health")):
        return "read"
    return "write"


class ApprovalQueue:
    def __init__(self, on_event=None):
        self.on_event = on_event
        self._lock = threading.Lock()
        self._items = {}

    def check_or_queue(self, cid, tool_name, tool_meta, arguments, user="default"):
        kind = classify_tool(tool_name, tool_meta)
        if kind == "read":
            return True, ""
        aid = uuid.uuid4().hex[:12]
        rec = {
            "action_id": aid,
            "user": str(user),
            "connector": str(cid),
            "tool": str(tool_name),
            "kind": kind,
            "arguments": dict(arguments or {}),
            "status": "pending",
            "created_at": time.time(),
            "result": None,
        }
        with self._lock:
            self._items[aid] = rec
        if self.on_event:
            self.on_event("approval_required", dict(rec))
        return False, aid

    def get(self, action_id):
        with self._lock:
            item = self._items.get(str(action_id))
            return dict(item) if item else None

    def list_pending(self):
        with self._lock:
            return [dict(v) for v in self._items.values() if v["status"] == "pending"]

    def resolve(self, action_id, decision, manager=None, edited_args=None):
        with self._lock:
            rec = self._items.get(str(action_id))
            if not rec:
                raise KeyError(f"unknown action_id {action_id}")
            if rec["status"] != "pending":
                return dict(rec)
            dec = str(decision or "").lower()
            if dec not in ("approve", "edit", "reject"):
                raise ValueError("decision must be approve, edit, or reject")
            if dec == "reject":
                rec["status"] = "rejected"
                rec["result"] = "rejected by user"
                return dict(rec)
            if dec == "edit" and isinstance(edited_args, dict):
                rec["arguments"] = dict(edited_args)
            rec["status"] = "approved"
        if manager is not None:
            tr = manager.connect(rec["connector"], user=rec["user"])
            res = tr.call_tool(rec["tool"], rec["arguments"])
            with self._lock:
                rec["status"] = "executed"
                rec["result"] = res
                return dict(rec)
        return dict(rec)
