import signal
import threading


class TerminalCoControl:
    def __init__(self, policy, input_fn=input, out_fn=print):
        self.policy = policy
        self.input_fn = input_fn
        self.out_fn = out_fn
        self.lock = threading.Lock()

    def approve(self, kind, target, default_key):
        with self.lock:
            if kind == "upload_file":
                self.out_fn(f"\nAllow uploading files to origin? ({target})")
                try:
                    ans = self.input_fn("Yes, allow this time [y/N]: ").strip().lower()
                except EOFError:
                    ans = "n"
                return ans == "y"

            rule_kind = "download" if kind == "download" else "execute"
            if rule_kind == "download" and str(target).lower().startswith(("data:", "blob:")):
                self.out_fn(f"\nAllow the browser agent to download a file? ({target})")
                try:
                    ans = self.input_fn("Yes, allow this time [y/N]: ").strip().lower()
                except EOFError:
                    ans = "n"
                return ans == "y"

            label = "Allow the browser agent to download a file?" if rule_kind == "download" else "Allow executing actions on this URL?"
            key = default_key
            while True:
                self.out_fn(f"\n{label}\n  target: {target}\n  scope:  {key}")
                try:
                    ans = self.input_fn("[y=once / c=conversation / a=always / e=edit / N=no]: ").strip().lower()
                except EOFError:
                    return False
                if ans == "e":
                    try:
                        edited = self.input_fn(f"New domain/host [{key}]: ").strip()
                    except EOFError:
                        return False
                    if edited:
                        probe = edited if "://" in edited else f"https://{edited}/"
                        if self.policy.evaluate_url(probe, kind=rule_kind) == "deny":
                            self.out_fn(f"Blocked by hard policy: {edited}")
                            return False
                        key = self.policy.target_key(probe) if "://" in edited else edited.lower().rstrip(".")
                    continue
                if ans == "y":
                    self.policy.grant("once", key, kind=rule_kind)
                    return True
                if ans == "c":
                    self.policy.grant("conv", key, kind=rule_kind)
                    return True
                if ans == "a":
                    self.policy.grant("always", key, kind=rule_kind)
                    return True
                return False


class SigintTakeover:
    def __init__(self, stop_event):
        self.stop_event = stop_event
        self._old = None
        self._installed = False

    def __enter__(self):
        if threading.current_thread() is threading.main_thread():
            self._old = signal.getsignal(signal.SIGINT)
            def _handler(signum, frame):
                self.stop_event.set()
            signal.signal(signal.SIGINT, _handler)
            self._installed = True
        return self

    def __exit__(self, *exc):
        if self._installed and self._old is not None:
            signal.signal(signal.SIGINT, self._old)


class AuthSessionStore:
    def __init__(self):
        self._lock = threading.Lock()
        self._paused = {}

    def pause(self, session_id, page_id, url, goal, message=""):
        with self._lock:
            self._paused[str(session_id)] = {
                "page_id": page_id,
                "url": url,
                "goal": goal,
                "message": message,
            }

    def get(self, session_id):
        with self._lock:
            return dict(self._paused.get(str(session_id)) or {})

    def pop(self, session_id):
        with self._lock:
            return self._paused.pop(str(session_id), None)

    @staticmethod
    def is_resume_phrase(text):
        t = str(text or "").strip().lower()
        return any(p in t for p in ("signed in", "logged in", "continue", "resumed", "done login"))
