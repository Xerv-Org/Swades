import datetime
import hashlib
import hmac
import json
import os
import re
import secrets
import threading
import time
import uuid

from engine.runner import RunnerError
from engine.workspaces import ID_RE, WorkspaceError, atomic_write_json

MAX_WEBHOOK_BYTES = 256 * 1024
MAX_PAYLOAD_CHARS = 8 * 1024


class RoutineError(Exception):
    def __init__(self, code, message, status=400, details=None):
        super().__init__(message)
        self.code = code
        self.message = message
        self.status = status
        self.details = details or {}


def _parse_field(expr, lo, hi, dow=False):
    vals = set()
    for part in str(expr).split(","):
        part = part.strip()
        if not part:
            raise RoutineError("invalid_cron", f"empty cron token in {expr}", 400)
        if "/" in part:
            base, step_s = part.split("/", 1)
            if not step_s.isdigit() or int(step_s) <= 0:
                raise RoutineError("invalid_cron", f"invalid step in {part}", 400)
            step = int(step_s)
        else:
            base, step = part, 1
        if base == "*":
            a, b = lo, hi
        elif "-" in base:
            sa, sb = base.split("-", 1)
            if not (sa.isdigit() and sb.isdigit()):
                raise RoutineError("invalid_cron", f"invalid range in {part}", 400)
            a, b = int(sa), int(sb)
        else:
            if not base.isdigit():
                raise RoutineError("invalid_cron", f"invalid value in {part}", 400)
            a = b = int(base)
        hi_allow = 7 if dow else hi
        if a < lo or b > hi_allow or a > b:
            raise RoutineError("invalid_cron", f"out of range in {part}", 400)
        for v in range(a, b + 1, step):
            vals.add(0 if (dow and v == 7) else v)
    return vals


def parse_cron(expr):
    parts = str(expr or "").strip().split()
    if len(parts) != 5:
        raise RoutineError("invalid_cron", "cron must have 5 fields", 400)
    return (
        _parse_field(parts[0], 0, 59),
        _parse_field(parts[1], 0, 23),
        _parse_field(parts[2], 1, 31),
        _parse_field(parts[3], 1, 12),
        _parse_field(parts[4], 0, 6, dow=True),
    )


def next_cron_time(expr, after_ts=None):
    mins, hrs, doms, mons, dows = parse_cron(expr)
    base = int(after_ts if after_ts is not None else time.time())
    dt = datetime.datetime.fromtimestamp(base - (base % 60) + 60, tz=datetime.timezone.utc)
    limit = dt + datetime.timedelta(days=366)
    while dt < limit:
        if dt.month not in mons:
            nm = dt.month + 1
            ny = dt.year + (1 if nm > 12 else 0)
            dt = dt.replace(year=ny, month=(1 if nm > 12 else nm), day=1, hour=0, minute=0)
            continue
        py_dow = (dt.weekday() + 1) % 7
        if dt.day not in doms or py_dow not in dows:
            dt = (dt + datetime.timedelta(days=1)).replace(hour=0, minute=0)
            continue
        if dt.hour not in hrs:
            dt = (dt + datetime.timedelta(hours=1)).replace(minute=0)
            continue
        if dt.minute not in mins:
            dt = dt + datetime.timedelta(minutes=1)
            continue
        return dt.timestamp()
    raise RoutineError("invalid_cron", "no matching cron time within 366 days", 400)


def redact_routine(rec, include_secret=False):
    out = dict(rec)
    if not include_secret:
        out.pop("webhook_secret", None)
    return out


class RoutineStore:
    def __init__(self, workspaces, runner):
        self.workspaces = workspaces
        self.runner = runner
        self._lock = threading.Lock()
        if self.runner is not None and hasattr(self.runner, "set_on_complete"):
            self.runner.set_on_complete(self._on_run_complete)

    def _reg_path(self, owner_id):
        if not ID_RE.fullmatch(str(owner_id or "")):
            raise RoutineError("invalid_id", "invalid owner_id", 400)
        return self.workspaces.engine_home / "owners" / owner_id / "routines.json"

    def _load(self, owner_id):
        p = self._reg_path(owner_id)
        if not p.is_file():
            return {}
        try:
            d = json.loads(p.read_text(encoding="utf-8"))
            return d if isinstance(d, dict) else {}
        except Exception:
            return {}

    def _save(self, owner_id, data):
        atomic_write_json(self._reg_path(owner_id), data)

    def _min_interval(self):
        return max(1, int(os.environ.get("SWADES_ROUTINE_MIN_INTERVAL", "5")))

    def _compute_next(self, rec, now):
        if not rec.get("enabled"):
            return None
        tm = rec.get("trigger_mode") or rec.get("trigger_type")
        if tm == "cron":
            return next_cron_time(rec["cron"], now)
        if tm == "interval":
            return now + int(rec["interval_sec"])
        if tm == "once":
            if rec.get("run_at") is not None:
                return float(rec["run_at"])
            return now + int(rec.get("delay_seconds") or rec.get("interval_sec") or 30)
        return None

    def _on_run_complete(self, run):
        if run.get("source") != "routine" or run.get("status") != "done" or run.get("exit_code") != 0:
            return
        owner_id = run.get("owner_id") or "default"
        parent_id = run.get("routine_id") or ""
        if not parent_id:
            return
        with self._lock:
            reg = self._load(owner_id)
            children = [
                cid for cid, r in reg.items()
                if r.get("enabled") and (r.get("trigger_mode") or r.get("trigger_type")) == "after_routine" and r.get("after_routine_id") == parent_id
            ]
        prev_out = str(run.get("result") or "")[:MAX_PAYLOAD_CHARS]
        for cid in children:
            try:
                self.trigger(owner_id, cid, prev_output=prev_out, from_scheduler=True)
            except Exception:
                pass

    def create(self, owner_id, workspace_id, data):
        self.workspaces.get_workspace(owner_id, workspace_id)
        rid = str(data.get("id") or uuid.uuid4().hex[:12]).strip()
        if not ID_RE.fullmatch(rid):
            raise RoutineError("invalid_id", "invalid routine_id", 400)
        tt = str(data.get("trigger_mode") or data.get("trigger_type") or "").strip()
        if data.get("once") and tt in ("", "interval"):
            tt = "once"
        if tt not in ("once", "cron", "interval", "webhook", "after_routine"):
            raise RoutineError("invalid_trigger", "trigger_mode must be once, cron, interval, webhook, or after_routine", 400)
        prompt = str(data.get("prompt") or "").strip()
        if not prompt:
            raise RoutineError("empty_prompt", "prompt is required", 400)
        cron_expr = ""
        interval_sec = None
        delay_seconds = None
        run_at = None
        after_routine_id = ""
        secret = ""
        if tt == "cron":
            cron_expr = str(data.get("cron") or "").strip()
            parse_cron(cron_expr)
        elif tt == "interval":
            try:
                interval_sec = int(data.get("interval_sec") if data.get("interval_sec") is not None else data.get("interval_seconds"))
            except (TypeError, ValueError):
                raise RoutineError("invalid_interval", "interval_sec must be an integer", 400)
            if interval_sec < self._min_interval():
                raise RoutineError("invalid_interval", f"interval_sec must be >= {self._min_interval()}", 400)
        elif tt == "once":
            if data.get("run_at") is not None:
                try:
                    run_at = float(data["run_at"])
                except (TypeError, ValueError):
                    raise RoutineError("invalid_run_at", "run_at must be a timestamp", 400)
            else:
                raw_d = data.get("delay_seconds") if data.get("delay_seconds") is not None else (data.get("interval_sec") if data.get("interval_sec") is not None else 30)
                try:
                    delay_seconds = int(raw_d)
                except (TypeError, ValueError):
                    raise RoutineError("invalid_delay", "delay_seconds must be an integer", 400)
                if delay_seconds < 1:
                    raise RoutineError("invalid_delay", "delay_seconds must be >= 1", 400)
        elif tt == "after_routine":
            after_routine_id = str(data.get("after_routine_id") or "").strip()
            if not after_routine_id or after_routine_id == rid:
                raise RoutineError("invalid_after_routine", "valid after_routine_id is required", 400)
            with self._lock:
                if after_routine_id not in self._load(owner_id):
                    raise RoutineError("not_found", f"parent routine {after_routine_id} not found", 404)
        else:
            secret = secrets.token_hex(32)

        target_mode = str(data.get("target_mode") or "same_space").strip()
        if target_mode not in ("same_space", "new_space", "specific_space"):
            raise RoutineError("invalid_target_mode", "target_mode must be same_space, new_space, or specific_space", 400)
        target_ws_id = str(data.get("target_workspace_id") or "").strip()
        if target_mode == "specific_space":
            if not target_ws_id:
                raise RoutineError("invalid_target_workspace", "target_workspace_id is required for specific_space", 400)
            self.workspaces.get_workspace(owner_id, target_ws_id)
        notify_mode = str(data.get("notify_mode") or "always").strip()
        if notify_mode not in ("always", "on_change", "silent"):
            raise RoutineError("invalid_notify_mode", "notify_mode must be always, on_change, or silent", 400)
        git_isolation = str(data.get("git_isolation") or "none").strip()
        if git_isolation not in ("none", "worktree"):
            raise RoutineError("invalid_git_isolation", "git_isolation must be none or worktree", 400)
        origin = str(data.get("origin") or "user").strip()
        if origin not in ("user", "agent"):
            origin = "user"
        spawn_depth = max(0, int(data.get("spawn_depth") or 0))
        if origin == "agent" or spawn_depth > 0:
            if spawn_depth >= 3:
                raise RoutineError("spawn_depth_exceeded", "max routine spawn_depth (3) reached", 400)
            with self._lock:
                enabled_ws = sum(
                    1 for item in self._load(owner_id).values()
                    if item.get("workspace_id") == workspace_id and item.get("enabled")
                )
            if enabled_ws >= 10:
                raise RoutineError("routine_limit_reached", "max enabled routines (10) per workspace reached", 400)

        mode = str(data.get("mode") or "auto")
        if mode not in ("auto", "plan"):
            raise RoutineError("invalid_mode", "mode must be auto or plan", 400)
        profile = str(data.get("profile") or "auto")
        if profile not in ("auto", "code", "bot", "hybrid"):
            raise RoutineError("invalid_profile", "invalid profile", 400)
        cap = int(data.get("max_runs_per_day", 48))
        if cap < 1:
            raise RoutineError("invalid_cap", "max_runs_per_day must be >= 1", 400)

        now = time.time()
        rec = {
            "id": rid,
            "owner_id": owner_id,
            "workspace_id": workspace_id,
            "name": str(data.get("name") or rid)[:120],
            "enabled": bool(data.get("enabled", True)),
            "trigger_type": tt,
            "trigger_mode": tt,
            "cron": cron_expr,
            "interval_sec": interval_sec,
            "delay_seconds": delay_seconds,
            "run_at": run_at,
            "after_routine_id": after_routine_id,
            "target_mode": target_mode,
            "target_workspace_id": target_ws_id,
            "notify_mode": notify_mode,
            "git_isolation": git_isolation,
            "origin": origin,
            "spawn_depth": spawn_depth,
            "webhook_secret": secret,
            "prompt": prompt,
            "mode": mode,
            "profile": profile,
            "plugins": data.get("plugins"),
            "continue_session": bool(data.get("continue_session", False)),
            "isolate_branch": bool(data.get("isolate_branch", True)),
            "overlap_policy": "skip",
            "max_runs_per_day": cap,
            "last_run_id": "",
            "last_triggered_at": None,
            "last_status": "",
            "next_run_at": None,
            "runs_today": 0,
            "runs_today_date": datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%d"),
            "created_at": now,
            "updated_at": now,
        }
        rec["next_run_at"] = self._compute_next(rec, now)
        with self._lock:
            reg = self._load(owner_id)
            if rid in reg:
                raise RoutineError("already_exists", f"routine {rid} already exists", 409)
            reg[rid] = rec
            self._save(owner_id, reg)
        return redact_routine(rec, include_secret=(tt == "webhook"))

    def list_for_workspace(self, owner_id, workspace_id):
        self.workspaces.get_workspace(owner_id, workspace_id)
        with self._lock:
            reg = self._load(owner_id)
            items = [redact_routine(r) for r in reg.values() if r.get("workspace_id") == workspace_id]
        return sorted(items, key=lambda x: x.get("created_at", 0), reverse=True)

    def get(self, owner_id, routine_id):
        if not ID_RE.fullmatch(str(routine_id or "")):
            raise RoutineError("invalid_id", "invalid routine_id", 400)
        with self._lock:
            reg = self._load(owner_id)
            r = reg.get(routine_id)
            if not r:
                raise RoutineError("not_found", f"routine {routine_id} not found", 404)
            return redact_routine(r)

    def update(self, owner_id, routine_id, patch):
        with self._lock:
            reg = self._load(owner_id)
            r = reg.get(routine_id)
            if not r:
                raise RoutineError("not_found", f"routine {routine_id} not found", 404)
            if "enabled" in patch:
                r["enabled"] = bool(patch["enabled"])
            if "name" in patch:
                r["name"] = str(patch["name"])[:120]
            if "prompt" in patch:
                p = str(patch["prompt"] or "").strip()
                if not p:
                    raise RoutineError("empty_prompt", "prompt cannot be empty", 400)
                r["prompt"] = p
            if "trigger_mode" in patch or "trigger_type" in patch:
                ntm = str(patch.get("trigger_mode") or patch.get("trigger_type") or "").strip()
                if ntm not in ("once", "cron", "interval", "webhook", "after_routine"):
                    raise RoutineError("invalid_trigger", "invalid trigger_mode", 400)
                r["trigger_mode"] = ntm
                r["trigger_type"] = ntm
                if ntm == "interval" and not r.get("interval_sec"):
                    r["interval_sec"] = max(self._min_interval(), int(r.get("delay_seconds") or 60))
                if ntm == "once" and not r.get("delay_seconds") and r.get("run_at") is None:
                    r["delay_seconds"] = int(r.get("interval_sec") or 30)
            if "delay_seconds" in patch and patch["delay_seconds"] is not None:
                ds = int(patch["delay_seconds"])
                if ds < 1:
                    raise RoutineError("invalid_delay", "delay_seconds must be >= 1", 400)
                r["delay_seconds"] = ds
            if "target_mode" in patch:
                tmd = str(patch["target_mode"] or "").strip()
                if tmd not in ("same_space", "new_space", "specific_space"):
                    raise RoutineError("invalid_target_mode", "invalid target_mode", 400)
                r["target_mode"] = tmd
            if "target_workspace_id" in patch:
                twid = str(patch["target_workspace_id"] or "").strip()
                if twid:
                    self.workspaces.get_workspace(owner_id, twid)
                r["target_workspace_id"] = twid
            if (r.get("target_mode") == "specific_space") and not r.get("target_workspace_id"):
                raise RoutineError("invalid_target_workspace", "target_workspace_id is required for specific_space", 400)
            if "notify_mode" in patch:
                nmd = str(patch["notify_mode"] or "").strip()
                if nmd not in ("always", "on_change", "silent"):
                    raise RoutineError("invalid_notify_mode", "invalid notify_mode", 400)
                r["notify_mode"] = nmd
            if "git_isolation" in patch:
                gi = str(patch["git_isolation"] or "").strip()
                if gi not in ("none", "worktree"):
                    raise RoutineError("invalid_git_isolation", "invalid git_isolation", 400)
                r["git_isolation"] = gi
            if "cron" in patch and (r.get("trigger_mode") or r.get("trigger_type")) == "cron":
                parse_cron(patch["cron"])
                r["cron"] = str(patch["cron"]).strip()
            if "interval_sec" in patch and (r.get("trigger_mode") or r.get("trigger_type")) == "interval":
                iv = int(patch["interval_sec"])
                if iv < self._min_interval():
                    raise RoutineError("invalid_interval", f"interval_sec must be >= {self._min_interval()}", 400)
                r["interval_sec"] = iv
            if "max_runs_per_day" in patch:
                cap = int(patch["max_runs_per_day"])
                if cap < 1:
                    raise RoutineError("invalid_cap", "max_runs_per_day must be >= 1", 400)
                r["max_runs_per_day"] = cap
            r["updated_at"] = time.time()
            r["next_run_at"] = self._compute_next(r, r["updated_at"])
            reg[routine_id] = r
            self._save(owner_id, reg)
            return redact_routine(r)

    def delete(self, owner_id, routine_id):
        with self._lock:
            reg = self._load(owner_id)
            if routine_id not in reg:
                raise RoutineError("not_found", f"routine {routine_id} not found", 404)
            reg.pop(routine_id, None)
            self._save(owner_id, reg)
        return {"deleted": True, "id": routine_id}

    def counts(self):
        owners_dir = self.workspaces.engine_home / "owners"
        if not owners_dir.is_dir():
            return 0, 0
        total, active = 0, 0
        for f in owners_dir.glob("*/routines.json"):
            try:
                reg = json.loads(f.read_text(encoding="utf-8"))
                total += len(reg)
                active += sum(1 for r in reg.values() if r.get("enabled"))
            except Exception:
                pass
        return total, active

    def reset_schedules_on_boot(self):
        owners_dir = self.workspaces.engine_home / "owners"
        if not owners_dir.is_dir():
            return
        now = time.time()
        with self._lock:
            for f in owners_dir.glob("*/routines.json"):
                try:
                    reg = json.loads(f.read_text(encoding="utf-8"))
                except Exception:
                    continue
                changed = False
                for r in reg.values():
                    tm = r.get("trigger_mode") or r.get("trigger_type")
                    if tm == "once" and r.get("next_run_at") is not None:
                        continue
                    nxt = self._compute_next(r, now)
                    if r.get("next_run_at") != nxt:
                        r["next_run_at"] = nxt
                        changed = True
                if changed:
                    atomic_write_json(f, reg)

    def trigger(self, owner_id, routine_id, payload_text=None, prev_output=None, from_scheduler=False):
        now = time.time()
        today = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%d")
        with self._lock:
            reg = self._load(owner_id)
            r = reg.get(routine_id)
            if not r:
                raise RoutineError("not_found", f"routine {routine_id} not found", 404)
            if not r.get("enabled") and from_scheduler:
                return {"skipped": True, "reason": "disabled"}
            if not r.get("enabled") and payload_text is not None:
                return {"skipped": True, "reason": "disabled"}
            if r.get("runs_today_date") != today:
                r["runs_today_date"] = today
                r["runs_today"] = 0
            tm = r.get("trigger_mode") or r.get("trigger_type")
            if from_scheduler:
                if tm == "once":
                    r["enabled"] = False
                    r["next_run_at"] = None
                else:
                    r["next_run_at"] = self._compute_next(r, now)
            if r["runs_today"] >= int(r.get("max_runs_per_day", 48)):
                r["last_status"] = "skipped_daily_cap"
                r["updated_at"] = now
                self._save(owner_id, reg)
                return {"skipped": True, "reason": "skipped_daily_cap", "routine_id": routine_id}
            tmode = r.get("target_mode") or "same_space"
            ws_id = r["workspace_id"]
            if tmode == "specific_space" and r.get("target_workspace_id"):
                ws_id = r["target_workspace_id"]
            prompt = r["prompt"]
            now_iso = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
            safe_p = str(payload_text or "")[:MAX_PAYLOAD_CHARS]
            safe_prev = str(prev_output or "")[:MAX_PAYLOAD_CHARS]
            prompt = prompt.replace("{{now}}", now_iso).replace("{{trigger.type}}", str(tm or ""))
            if "{{trigger.payload}}" in prompt or "{{payload}}" in prompt:
                prompt = prompt.replace("{{trigger.payload}}", safe_p).replace("{{payload}}", safe_p)
            elif payload_text is not None:
                prompt = f"{prompt}\n\n[Webhook Payload]\n{safe_p}"
            if "{{prev_output}}" in prompt:
                prompt = prompt.replace("{{prev_output}}", safe_prev)
            elif prev_output:
                prompt = f"{prompt}\n\n[Previous Routine Output]\n{safe_prev}"
            cont = ""
            if tmode != "new_space" and r.get("continue_session"):
                ws = self.workspaces.get_workspace(owner_id, ws_id)
                cont = ws.get("last_session_id", "")
            r_copy = dict(r)
            self._save(owner_id, reg)

        if tmode == "new_space":
            stamp = datetime.datetime.now().strftime("%H:%M")
            new_ws = self.workspaces.create_workspace(owner_id, name=f"{r_copy['name'][:32]} • {stamp}")
            ws_id = new_ws["id"]

        try:
            run = self.runner.start_run(
                owner_id,
                ws_id,
                prompt=prompt,
                mode=r_copy.get("mode", "auto"),
                profile=r_copy.get("profile", "auto"),
                plugins=r_copy.get("plugins"),
                continue_session=cont,
                isolate_branch=bool(r_copy.get("isolate_branch", True)),
                meta={
                    "source": "routine",
                    "routine_id": r_copy["id"],
                    "routine_name": r_copy["name"],
                    "target_mode": tmode,
                    "notify_mode": r_copy.get("notify_mode") or "always",
                    "git_isolation": r_copy.get("git_isolation") or "none",
                    "spawn_depth": int(r_copy.get("spawn_depth") or 0) + 1,
                },
            )
            status = "completed" if (tm == "once" and from_scheduler) else "triggered"
            run_id = run["id"]
        except (WorkspaceError, RunnerError) as exc:
            if exc.status in (409, 429):
                with self._lock:
                    reg = self._load(owner_id)
                    if routine_id in reg:
                        reg[routine_id]["last_status"] = "skipped_busy"
                        reg[routine_id]["updated_at"] = time.time()
                        self._save(owner_id, reg)
                return {"skipped": True, "reason": "skipped_busy", "routine_id": routine_id}
            raise

        with self._lock:
            reg = self._load(owner_id)
            if routine_id in reg:
                reg[routine_id]["last_run_id"] = run_id
                reg[routine_id]["last_triggered_at"] = now
                reg[routine_id]["last_status"] = status
                reg[routine_id]["runs_today"] = int(reg[routine_id].get("runs_today", 0)) + 1
                reg[routine_id]["runs_today_date"] = today
                reg[routine_id]["updated_at"] = time.time()
                self._save(owner_id, reg)
        return {"run_id": run_id, "routine_id": routine_id}

    def verify_and_trigger_webhook(self, owner_id, routine_id, sig_header, raw_body):
        with self._lock:
            reg = self._load(owner_id)
            r = reg.get(routine_id)
            if not r or r.get("trigger_type") != "webhook":
                raise RoutineError("not_found", f"webhook routine {routine_id} not found", 404)
            secret = r.get("webhook_secret") or ""
        sig = str(sig_header or "").strip()
        if not sig.startswith("sha256=") or not secret:
            raise RoutineError("unauthorized", "missing or invalid webhook signature", 401)
        expected = hmac.new(secret.encode("utf-8"), raw_body, hashlib.sha256).hexdigest()
        if not hmac.compare_digest(sig[7:].lower(), expected):
            raise RoutineError("unauthorized", "invalid webhook signature", 401)
        text = raw_body.decode("utf-8", "replace")
        return self.trigger(owner_id, routine_id, payload_text=text, from_scheduler=False)


class RoutineScheduler:
    def __init__(self, store, tick_sec=None):
        self.store = store
        self.tick_sec = float(tick_sec if tick_sec is not None else os.environ.get("SWADES_ROUTINE_TICK_SEC", "5"))
        self._stop = threading.Event()
        self._thread = None

    def start(self):
        self.store.reset_schedules_on_boot()
        if self._thread and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = threading.Thread(target=self._loop, daemon=True)
        self._thread.start()

    def stop(self):
        self._stop.set()
        if self._thread:
            self._thread.join(timeout=2)

    def _loop(self):
        while not self._stop.is_set():
            try:
                self.tick()
            except Exception:
                pass
            self._stop.wait(self.tick_sec)

    def tick(self):
        owners_dir = self.store.workspaces.engine_home / "owners"
        if not owners_dir.is_dir():
            return
        now = time.time()
        due = []
        with self.store._lock:
            for f in owners_dir.glob("*/routines.json"):
                owner_id = f.parent.name
                try:
                    reg = json.loads(f.read_text(encoding="utf-8"))
                except Exception:
                    continue
                for rid, r in reg.items():
                    nxt = r.get("next_run_at")
                    tm = r.get("trigger_mode") or r.get("trigger_type")
                    if r.get("enabled") and tm in ("once", "cron", "interval") and nxt is not None and nxt <= now:
                        due.append((owner_id, rid))
        for owner_id, rid in due:
            try:
                self.store.trigger(owner_id, rid, from_scheduler=True)
            except Exception:
                pass
