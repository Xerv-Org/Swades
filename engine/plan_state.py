"""Unified thread-safe PlanStore persisted as plan.json per workspace/session."""

import datetime
import json
import os
import tempfile
import threading
import uuid
from pathlib import Path

VALID_STEP_STATUSES = frozenset({"pending", "in_progress", "completed", "failed", "skipped"})
DONE_STEP_STATUSES = frozenset({"completed", "skipped"})


def _iso_now():
    return datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _atomic_write_json(path, data):
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=str(p.parent), prefix=".plan_tmp_")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(data, f, indent=2, ensure_ascii=False)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, p)
    except Exception:
        if os.path.exists(tmp):
            os.unlink(tmp)
        raise


def _normalize_step(idx, item):
    if isinstance(item, str):
        title, status, detail, subagent_id = item.strip(), "pending", None, None
        started_at, completed_at = None, None
    elif isinstance(item, dict):
        title = str(item.get("title") or "").strip()
        status = str(item.get("status") or "pending").strip().lower()
        if status not in VALID_STEP_STATUSES:
            status = "pending"
        detail = str(item["detail"]).strip() if item.get("detail") else None
        subagent_id = str(item["subagent_id"]).strip() if item.get("subagent_id") else None
        started_at = item.get("started_at")
        completed_at = item.get("completed_at")
    else:
        raise ValueError(f"invalid step entry: {item!r}")
    if not title:
        raise ValueError("step title cannot be empty")
    now = _iso_now()
    if status == "in_progress" and not started_at:
        started_at = now
    if status in ("completed", "failed", "skipped") and not completed_at:
        completed_at = now
    return {
        "id": f"s{idx}",
        "title": title[:120],
        "status": status,
        "detail": detail,
        "subagent_id": subagent_id,
        "started_at": started_at,
        "completed_at": completed_at,
    }


def _compute_plan_status(steps):
    if not steps:
        return "completed"
    if all(s["status"] in DONE_STEP_STATUSES for s in steps):
        return "completed"
    if any(s["status"] == "failed" for s in steps) and not any(s["status"] == "in_progress" for s in steps):
        return "active"
    return "active"


class PlanStore:
    """Thread-safe persistent plan state with atomic writes and change callbacks."""

    def __init__(self, plan_path, on_change=None):
        self.path = Path(plan_path)
        self.on_change = on_change
        self._lock = threading.RLock()

    def _emit(self, plan_dict, change_type):
        if self.on_change is not None:
            try:
                self.on_change(plan_dict, change_type)
            except Exception:
                pass

    def get_plan(self):
        with self._lock:
            if not self.path.is_file():
                return None
            try:
                data = json.loads(self.path.read_text(encoding="utf-8"))
                return data if isinstance(data, dict) else None
            except Exception:
                return None

    def set_plan(self, steps, title=None, start_first=False):
        if not steps:
            raise ValueError("steps cannot be empty")
        now = _iso_now()
        with self._lock:
            norm = [_normalize_step(i + 1, st) for i, st in enumerate(steps)]
            if start_first and norm and norm[0]["status"] == "pending":
                norm[0]["status"] = "in_progress"
                norm[0]["started_at"] = now
            plan = {
                "schema_version": 1,
                "plan_id": f"plan_{uuid.uuid4().hex[:10]}",
                "title": str(title).strip()[:120] if title else None,
                "status": _compute_plan_status(norm),
                "created_at": now,
                "updated_at": now,
                "steps": norm,
            }
            _atomic_write_json(self.path, plan)
        self._emit(plan, "create")
        return plan

    def _find_step_index(self, steps, step_id_or_index):
        if isinstance(step_id_or_index, int) or (isinstance(step_id_or_index, str) and step_id_or_index.isdigit()):
            idx = int(step_id_or_index) - 1
            if 0 <= idx < len(steps):
                return idx
        sid = str(step_id_or_index or "").strip()
        for i, s in enumerate(steps):
            if s["id"] == sid:
                return i
        raise ValueError(f"unknown step: {step_id_or_index!r}")

    def update_step(self, step_id_or_index, status, detail=None, subagent_id=None, title=None):
        st = str(status or "").strip().lower()
        if st not in VALID_STEP_STATUSES:
            raise ValueError(f"invalid status {status!r}")
        now = _iso_now()
        with self._lock:
            plan = self.get_plan()
            if not plan:
                raise ValueError("no active plan")
            steps = list(plan.get("steps") or [])
            idx = self._find_step_index(steps, step_id_or_index)
            step = dict(steps[idx])
            step["status"] = st
            if detail is not None:
                step["detail"] = str(detail).strip()[:200] if detail else None
            if subagent_id is not None:
                step["subagent_id"] = str(subagent_id).strip()[:64] if subagent_id else None
            if title is not None and str(title).strip():
                step["title"] = str(title).strip()[:120]
            if st == "in_progress" and not step.get("started_at"):
                step["started_at"] = now
            if st in ("completed", "failed", "skipped"):
                if not step.get("started_at"):
                    step["started_at"] = now
                step["completed_at"] = now
            elif st == "pending":
                step["completed_at"] = None
            steps[idx] = step
            plan["steps"] = steps
            plan["status"] = _compute_plan_status(steps)
            plan["updated_at"] = now
            _atomic_write_json(self.path, plan)
        self._emit(plan, "update")
        return plan

    def revise_plan(self, steps, title=None):
        if not steps:
            raise ValueError("steps cannot be empty")
        now = _iso_now()
        with self._lock:
            cur = self.get_plan()
            if not cur:
                return self.set_plan(steps, title=title)
            old_by_title = {s["title"]: s for s in (cur.get("steps") or [])}
            new_steps = []
            for i, item in enumerate(steps):
                ns = _normalize_step(i + 1, item)
                prev = old_by_title.get(ns["title"])
                if prev and prev.get("status") in DONE_STEP_STATUSES and isinstance(item, str):
                    ns["status"] = prev["status"]
                    ns["started_at"] = prev.get("started_at")
                    ns["completed_at"] = prev.get("completed_at")
                    ns["detail"] = prev.get("detail")
                    ns["subagent_id"] = prev.get("subagent_id")
                new_steps.append(ns)
            cur["steps"] = new_steps
            if title is not None:
                cur["title"] = str(title).strip()[:120] if title else None
            cur["status"] = _compute_plan_status(new_steps)
            cur["updated_at"] = now
            _atomic_write_json(self.path, cur)
        self._emit(cur, "revise")
        return cur

    def append_steps(self, steps):
        if not steps:
            return self.get_plan()
        now = _iso_now()
        with self._lock:
            cur = self.get_plan()
            if not cur:
                return self.set_plan(steps)
            existing = list(cur.get("steps") or [])
            base = len(existing)
            for i, item in enumerate(steps):
                existing.append(_normalize_step(base + i + 1, item))
            cur["steps"] = existing
            cur["status"] = _compute_plan_status(existing)
            cur["updated_at"] = now
            _atomic_write_json(self.path, cur)
        self._emit(cur, "append")
        return cur

    def clear_plan(self):
        with self._lock:
            if self.path.is_file():
                self.path.unlink()
        self._emit(None, "clear")
        return None


def format_plan_summary(plan):
    if not plan or not plan.get("steps"):
        return "Plan cleared."
    steps = plan["steps"]
    done = sum(1 for s in steps if s["status"] in DONE_STEP_STATUSES)
    active = next((s for s in steps if s["status"] == "in_progress"), None)
    tail = f'; active: {active["id"]} "{active["title"]}"' if active else ""
    return f"Plan updated ({done}/{len(steps)} completed{tail})"
