import getpass, json, os, re, readline, shutil, sys, textwrap, threading, time, urllib.error, urllib.request, uuid

DEFAULT_MODELS = {
    "groq": "openai/gpt-oss-120b",
    "openai": "gpt-4o-mini",
    "openrouter": "openai/gpt-4o-mini",
    "gemini": "gemini-2.5-flash",
    "anthropic": "claude-3-5-sonnet-latest",
}

ENV_PROVIDERS = [
    ("GROQ_API_KEY", "groq", "https://api.groq.com/openai/v1"),
    ("OPENAI_API_KEY", "openai", "https://api.openai.com/v1"),
    ("OPENROUTER_API_KEY", "openrouter", "https://openrouter.ai/api/v1"),
    ("GEMINI_API_KEY", "gemini", "https://generativelanguage.googleapis.com/v1beta/openai"),
    ("ANTHROPIC_API_KEY", "anthropic", "https://api.anthropic.com/v1"),
]

ESSENTIAL_CMDS = ["/setup", "/plan", "/model", "/login", "/handoff", "/browser", "/help", "/exit"]


def render_plan_box(plan, term_width=None, frame_idx=0):
    if not plan or not plan.get("steps"):
        return ""
    w = max(38, min((term_width or _w()) - 2, 88))
    utf8 = "utf" in (getattr(sys.stdout, "encoding", "") or "utf-8").lower()
    tl, tr, bl, br, hz, vt = ("╭", "╮", "╰", "╯", "─", "│") if utf8 else ("+", "+", "+", "+", "-", "|")
    quad = ("▘", "▝", "▗", "▖") if utf8 else ("|", "/", "-", "\\")
    steps = plan["steps"]
    done = sum(1 for s in steps if s["status"] in ("completed", "skipped"))
    hdr = f" {plan.get('title') or 'Plan'} ({done}/{len(steps)}) "
    inner = w - 2
    top = f"{tl}{hz}{hdr[:inner - 2]}{hz * max(1, inner - 1 - len(hdr[:inner - 2]))}{tr}"
    bot = f"{bl}{hz * inner}{br}"
    lines = [top]
    for s in steps:
        st = s.get("status", "pending")
        if st == "completed":
            ico, col = ("✓" if utf8 else "v"), "\033[2;37m"
        elif st == "in_progress":
            ico, col = quad[frame_idx % len(quad)], "\033[1;97m"
        elif st == "failed":
            ico, col = ("✗" if utf8 else "x"), "\033[38;2;248;113;113m"
        elif st == "skipped":
            ico, col = ("–" if utf8 else "-"), "\033[2;37m"
        else:
            ico, col = ("○" if utf8 else "o"), "\033[0;37m"
        wrapped = textwrap.wrap(s.get("title", ""), width=max(16, inner - 4), break_long_words=False, break_on_hyphens=False) or [""]
        for wi, wln in enumerate(wrapped):
            prefix = f"{ico} " if wi == 0 else "  "
            pad = " " * max(0, inner - 2 - len(prefix) - len(wln))
            lines.append(f"{vt} {col}{prefix}{wln}{pad}\033[0m {vt}")
        if s.get("detail") and st == "failed":
            dwrap = textwrap.wrap(str(s["detail"]), width=max(16, inner - 4), break_long_words=False, break_on_hyphens=False)
            for dln in dwrap[:2]:
                pad = " " * max(0, inner - 4 - len(dln))
                lines.append(f"{vt}   \033[2;37m{dln}{pad}\033[0m {vt}")
    lines.append(bot)
    return "\n".join(lines)


def format_command_bar(width=None):
    w = max(32, (width or _w()) - 4)
    lines = textwrap.wrap("  ".join(ESSENTIAL_CMDS), width=w, break_long_words=False, break_on_hyphens=False)
    return "\n".join(f"  {ln}" for ln in lines)


def auto_detect_provider(cfg, replace, probe_ollama=True):
    if cfg.key and not cfg.model:
        return replace(cfg, model=DEFAULT_MODELS.get(cfg.provider, "openai/gpt-oss-120b"))
    if cfg.key and cfg.model:
        return cfg
    for env_k, prov, url in ENV_PROVIDERS:
        val = (os.environ.get(env_k) or "").strip()
        if val:
            return replace(cfg, provider=prov, base_url=url, key=val, model=cfg.model or DEFAULT_MODELS.get(prov, "openai/gpt-oss-120b"))
    if probe_ollama:
        try:
            with urllib.request.urlopen("http://127.0.0.1:11434/api/tags", timeout=0.3) as r:
                data = json.loads(r.read().decode("utf-8") or "{}")
            models = [m.get("name") for m in (data.get("models") or []) if m.get("name")]
            if models:
                return replace(cfg, provider="ollama", base_url="http://127.0.0.1:11434/v1", key="ollama", model=cfg.model or models[0])
        except Exception:
            pass
    return cfg


def run_setup_wizard(cfg, replace):
    print(f"\n{B}{C}Quick Setup{R} {D}(or press 5 / Ctrl+C to skip){R}")
    print(f"{D}Pick a provider: [1] Groq (Free & Fast)  [2] OpenAI  [3] OpenRouter  [4] Local Ollama  [5] Skip{R}")
    try:
        choice = input(f"{B}{C}choice [1]:{R} ").strip() or "1"
    except (EOFError, KeyboardInterrupt):
        print()
        return cfg
    if choice == "5" or choice.lower() == "skip":
        return cfg
    mapping = {
        "1": ("groq", "https://api.groq.com/openai/v1"),
        "2": ("openai", "https://api.openai.com/v1"),
        "3": ("openrouter", "https://openrouter.ai/api/v1"),
        "4": ("ollama", "http://127.0.0.1:11434/v1"),
    }
    prov, url = mapping.get(choice, mapping["1"])
    if prov == "ollama":
        cfg = replace(cfg, provider=prov, base_url=url, key="ollama", model="llama3.2")
        try:
            with urllib.request.urlopen("http://127.0.0.1:11434/api/tags", timeout=0.5) as r:
                models = [m.get("name") for m in (json.loads(r.read().decode("utf-8") or "{}").get("models") or []) if m.get("name")]
            if models:
                cfg = replace(cfg, model=models[0])
        except Exception:
            pass
    else:
        try:
            key = getpass.getpass(f"API key for {prov}: ").strip()
        except (EOFError, KeyboardInterrupt):
            print()
            return cfg
        if not key:
            return cfg
        cfg = replace(cfg, provider=prov, base_url=url, key=key, model=DEFAULT_MODELS.get(prov, "openai/gpt-oss-120b"))
    _save_prefs(cfg)
    print(f"{G}✓ Ready ({cfg.provider} / {cfg.model})! Type anything to start.{R}\n")
    return cfg

BG = "\033[48;2;0;0;0m"
R, B, D = "\033[0m" + BG, "\033[1m", "\033[38;2;150;150;150m"
W = "\033[38;2;255;255;255m"
C = "\033[38;2;221;131;67m"
G, Y, E = C, C, "\033[38;2;248;113;113m"
FRAMES = "⠋⠙⠹⠸⠼⠴⠦⠧⠇⠏"

def _fetch_models(url, key):
    if not url or not key:
        return [], "missing url or key"
    req = urllib.request.Request(f"{url.rstrip('/')}/models", headers={"Authorization": f"Bearer {key}", "User-Agent": "swades/1.0"})
    try:
        with urllib.request.urlopen(req, timeout=8) as r:
            data = json.loads(r.read().decode("utf-8", "replace"))
        ids = sorted({x["id"] for x in (data.get("data") or []) if isinstance(x, dict) and x.get("id")})
        return ids, ""
    except urllib.error.HTTPError as exc:
        return [], f"HTTP {exc.code}"
    except Exception as exc:
        return [], str(exc)

def _save_prefs(cfg):
    p = cfg.home / "tui.json"
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps({"provider": cfg.provider, "base_url": cfg.base_url, "model": cfg.model, "key": cfg.key}))
    os.chmod(p, 0o600)

def _load_prefs(cfg, replace):
    p = cfg.home / "tui.json"
    if not p.is_file():
        return cfg
    try:
        d = json.loads(p.read_text())
        return replace(cfg, provider=cfg.provider if os.environ.get("AGENT_PROVIDER") else d.get("provider", cfg.provider),
                       base_url=cfg.base_url if os.environ.get("AGENT_BASE_URL") else d.get("base_url", cfg.base_url),
                       model=cfg.model or d.get("model", ""), key=cfg.key or d.get("key", ""))
    except Exception:
        return cfg

def _w():
    return max(40, min(90, shutil.get_terminal_size((80, 24)).columns))

PAL = [(0, 0, 0), (92, 46, 20), (168, 92, 42), (232, 148, 88), (20, 20, 22), (72, 72, 78), (155, 155, 162), (205, 205, 212), (238, 238, 242)]
SPRITE = [
    "000000133330000000000000", "000322333330000000000000",
    "000223322267800000000000", "001232122688888000000000",
    "002321167888888700000000", "023212787778777870000000",
    "321127877776677770000000", "211677777764477777000000",
    "445777557764467677000000", "007886546764457677700000",
    "007777445775457667777000", "007777545776567667678700",
    "007777656777776667667770", "007777777777666666667770",
    "078777777777766666656660", "077777777777666666656660",
    "786777777776666666660000", "776677777666666666660000",
    "776677766666666556600000", "776567666666555555660000",
    "055066665555555556660000", "000006655555554566600000",
    "000006766550000555000000", "000000666550000000000000",
]

def _logo():
    out = []
    for y in range(0, len(SPRITE), 2):
        t, b = SPRITE[y], SPRITE[y + 1]
        row = "".join(f"\033[38;2;{PAL[int(t[x])][0]};{PAL[int(t[x])][1]};{PAL[int(t[x])][2]};48;2;{PAL[int(b[x])][0]};{PAL[int(b[x])][1]};{PAL[int(b[x])][2]}m▀" for x in range(len(t)))
        out.append(row + R)
    return out

def _banner(cfg):
    w = _w()
    mode = "strict" if os.environ.get("AGENT_STRICT") == "1" else "fast"
    root = str(cfg.root)
    if len(root) > 28:
        root = "..." + root[-25:]
    logo = _logo()
    bw = max(28, w - 28) if w >= 58 else w - 2
    def box(title, val):
        s = f" {title}: {val}"[:bw - 2]
        return f"{BG}{C}│{W}{s:<{bw - 2}}{C}│{R}"
    panel = [
        f"{BG}{C}╭{'─' * (bw - 2)}╮{R}",
        f"{BG}{C}│{W}{B}{' Swades AI':<{bw - 2}}{C}│{R}",
        f"{BG}{C}├{'─' * (bw - 2)}┤{R}",
        box("Model   ", cfg.model or "(unset)"),
        box("Provider", cfg.provider),
        box("Mode    ", mode),
        box("Root    ", root),
    ]
    try:
        import handoff_cli as _hc
        _rem = _hc.load_remote_config()
        if _rem and _rem.get("token"):
            panel.append(box("Remote  ", f"@{_rem.get('username', 'paired')}"))
    except Exception:
        pass
    panel.append(f"{BG}{C}╰{'─' * (bw - 2)}╯{R}")
    print()
    if w >= 58:
        pad = (len(logo) - len(panel)) // 2
        for i, row in enumerate(logo):
            right = panel[i - pad] if 0 <= i - pad < len(panel) else ""
            print(f" {row}  {right}")
    else:
        for row in logo:
            print(f"  {row}")
        for line in panel:
            print(f" {line}")
    print(f"\n{D}{format_command_bar(w)}{R}\n")
    if not cfg.model or not cfg.key:
        print(f"{C}  ! Run /setup to connect a provider in 10 seconds.{R}\n")

def _daemon_req(method, path, body=None):
    base = (os.environ.get("SWADES_DAEMON_URL") or "http://127.0.0.1:6081").rstrip("/")
    tok = os.environ.get("SWADES_API_TOKEN") or ""
    hdrs = {"Content-Type": "application/json"}
    if tok:
        hdrs["Authorization"] = f"Bearer {tok}"
    data = json.dumps(body).encode("utf-8") if body is not None else None
    req = urllib.request.Request(f"{base}{path}", data=data, headers=hdrs, method=method)
    with urllib.request.urlopen(req, timeout=5) as r:
        return json.loads(r.read().decode("utf-8") or "{}")


def _daemon_ws_id(cfg):
    if os.environ.get("SWADES_WORKSPACE_ID"):
        return os.environ["SWADES_WORKSPACE_ID"]
    wss = (_daemon_req("GET", "/v1/workspaces").get("workspaces") or [])
    root_s = str(cfg.root)
    for w in wss:
        if w.get("root") == root_s:
            return w["id"]
    if wss:
        return wss[0]["id"]
    created = _daemon_req("POST", "/v1/workspaces", {"name": cfg.root.name or "tui"})
    return created["id"]


def _poll_tui_routines(cfg, seen):
    try:
        wid = _daemon_ws_id(cfg)
        runs = (_daemon_req("GET", f"/v1/workspaces/{wid}/runs?limit=10").get("runs") or [])
        for r in runs:
            rid = r.get("id")
            if r.get("source") == "routine" and not r.get("suppressed") and r.get("status") in ("done", "error") and rid not in seen:
                seen.add(rid)
                br = f" (branch: {r['git_branch']})" if r.get("git_branch") else ""
                print(f"\n{C}⏱ [routine] {r.get('routine_name') or r.get('routine_id')} {r.get('status')}{br}{R}")
    except Exception:
        pass


def _parse_sec(spec):
    m = re.fullmatch(r"(\d+)\s*(s|m|h)?", str(spec or "").strip(), re.I)
    if not m:
        return None
    n, u = int(m.group(1)), (m.group(2) or "s").lower()
    return n * (3600 if u == "h" else 60 if u == "m" else 1)


def _cmd_routines(cfg):
    try:
        wid = _daemon_ws_id(cfg)
        rts = (_daemon_req("GET", f"/v1/workspaces/{wid}/routines").get("routines") or [])
        if not rts:
            print(f"{D}  No routines in workspace {wid}.{R}")
            return
        for r in rts:
            tm = r.get("trigger_mode") or r.get("trigger_type")
            spec = r.get("cron") if tm == "cron" else (f"{r.get('delay_seconds')}s" if tm == "once" else (f"{r.get('interval_sec')}s" if tm == "interval" else tm))
            st = r.get("last_status") or ("enabled" if r.get("enabled") else "paused")
            print(f"  {r['id']}  {r.get('name',''):18.18}  {tm}:{spec}  {r.get('target_mode','same_space')}  git={r.get('git_isolation','none')}  [{st}]")
    except Exception as exc:
        print(f"{E}✗ Daemon unavailable ({exc}){R}")


def _cmd_schedule(cfg, arg):
    parts = arg.split(None, 2)
    if len(parts) < 3 or parts[0].lower() not in ("once", "cron", "interval"):
        print(f"{Y}Usage: /schedule <once|cron|interval> <spec> <prompt>  (e.g. /schedule once 30s pytest){R}")
        return
    tm, spec, prompt = parts[0].lower(), parts[1], parts[2]
    if tm == "cron":
        cron_parts = arg.split(None, 6)
        if len(cron_parts) < 7:
            print(f"{Y}Usage: /schedule cron <m h dom mon dow> <prompt>{R}")
            return
        spec = " ".join(cron_parts[1:6])
        prompt = cron_parts[6]
    payload = {"name": prompt[:24], "trigger_mode": tm, "prompt": prompt}
    if (cfg.root / ".git").exists():
        payload["git_isolation"] = "worktree"
    if tm == "cron":
        payload["cron"] = spec
    else:
        secs = _parse_sec(spec)
        if not secs:
            print(f"{E}✗ Invalid duration '{spec}' (use e.g. 30s, 5m, 1h){R}")
            return
        payload["delay_seconds" if tm == "once" else "interval_sec"] = secs
    try:
        wid = _daemon_ws_id(cfg)
        res = _daemon_req("POST", f"/v1/workspaces/{wid}/routines", payload)
        print(f"{G}✓ Scheduled {res['id']} ({tm}, git={res.get('git_isolation','none')}){R}")
    except Exception as exc:
        print(f"{E}✗ {exc}{R}")


def _cmd_routine_ctl(arg):
    parts = arg.split(None, 1)
    if len(parts) < 2 or parts[0].lower() not in ("run", "pause", "resume", "delete"):
        print(f"{Y}Usage: /routine <run|pause|resume|delete> <id>{R}")
        return
    act, rid = parts[0].lower(), parts[1].strip()
    try:
        if act == "run":
            res = _daemon_req("POST", f"/v1/routines/{rid}/trigger")
            print(f"{G}✓ Triggered {rid} (run_id={res.get('run_id', 'skipped')}){R}")
        elif act == "delete":
            _daemon_req("DELETE", f"/v1/routines/{rid}")
            print(f"{G}✓ Deleted {rid}{R}")
        else:
            _daemon_req("PATCH", f"/v1/routines/{rid}", {"enabled": act == "resume"})
            print(f"{G}✓ {act.capitalize()}d {rid}{R}")
    except Exception as exc:
        print(f"{E}✗ {exc}{R}")


def _fmt_event(line):
    if line.startswith("=== cycle "):
        n = line.strip("= ")
        return f"\n{D}── {n} ──{R}"
    m = re.match(r"^(\s*)\[(\d+)\]\s+(\S+)\s+(\{.*?\})\s+->\s+(.*)$", line)
    if m:
        pad, _, tool, args, res = m.groups()
        bad = res.startswith("ERR") or (res.startswith("exit ") and not res.startswith("exit 0"))
        ico = f"{E}✗{R}" if bad else f"{G}✓{R}"
        short = args if len(args) <= 56 else args[:53] + "..."
        return f"{pad}  {ico} {C}{tool}{R} {D}{short}{R} {D}→{R} {res[:90]}"
    if line.startswith("checkpoint "):
        return f"  {D}◆ {line}{R}"
    if line.lstrip().startswith("thinking: "):
        return f"  {D}💭 {line.lstrip()[10:]}{R}"
    if line.lstrip().startswith("thought: "):
        return f"  {D}💬 {line.lstrip()[9:]}{R}"
    return f"  {D}{line}{R}"

def _fmt_answer(text):
    out, in_code = [], False
    for line in text.splitlines():
        if line.startswith("DONE (cycle "):
            out.append(f"\n{C}{B}✓ {line}{R}")
        elif line.startswith("```"):
            in_code = not in_code
            out.append(f"{C}{line}{R}")
        elif in_code:
            out.append(f"{BG}{W}  {line}{R}")
        elif line.startswith("#"):
            out.append(f"{C}{B}{line}{R}")
        else:
            rendered = re.sub(r"\*\*(.+?)\*\*", rf"{C}{B}\1{R}{W}", line)
            out.append(f"{W}{rendered}{R}")
    return "\n".join(out)

class _Spinner:
    def __init__(self):
        self._stop = threading.Event()
        self._t = None
    def start(self):
        self._stop.clear()
        t0 = time.time()
        def spin():
            i = 0
            while not self._stop.is_set():
                sys.stdout.write(f"\r\033[K{C}{FRAMES[i % len(FRAMES)]}{R} {D}Working... {time.time() - t0:.1f}s{R}")
                sys.stdout.flush()
                i += 1
                self._stop.wait(0.1)
        self._t = threading.Thread(target=spin, daemon=True)
        self._t.start()
    def clear(self):
        sys.stdout.write("\r\033[K")
        sys.stdout.flush()
    def stop(self):
        self._stop.set()
        if self._t:
            self._t.join(timeout=0.3)
        self.clear()

def _show_models(models):
    if not models:
        print(f"{Y}  No models fetched. Run /key <valid_key> or /models.{R}")
        return
    for i, mid in enumerate(models[:25], 1):
        print(f"{D}  [{C}{i:>2}{D}] {W}{mid}{R}")
    if len(models) > 25:
        print(f"{D}  ... +{len(models) - 25} more (type name or /model <#>){R}")
    print(f"{D}  Pick with /model <#> or /model <name>{R}")

def _set_provider(m, cfg, replace, name):
    p = name.lower()
    if p == "ollama":
        cfg = replace(cfg, provider="ollama", base_url="http://127.0.0.1:11434/v1", key=cfg.key or "local")
        models, _ = _fetch_models(cfg.base_url, cfg.key)
        _save_prefs(cfg)
        print(f"{G}✓ Provider: ollama ({cfg.base_url}){R}")
        _show_models(models)
        return cfg, models
    if p in m.PROVIDERS:
        url, envk = m.PROVIDERS[p]
        key = os.environ.get(envk, "") or cfg.key
        cfg = replace(cfg, provider=p, base_url=url, key=key)
        models, err = _fetch_models(url, key) if key else ([], "no key")
        _save_prefs(cfg)
        print(f"{G}✓ Provider: {p}{R}" + ("" if models else f" {D}(set /key <{envk}> to load models){R}"))
        if models:
            _show_models(models)
        return cfg, models
    print(f"{E}✗ Unknown provider {name} (options: {', '.join(m.PROVIDERS)}, ollama){R}")
    return cfg, []

def _start_bg_browser(m, cfg, replace, task, jobs, lock):
    with lock:
        jid = len(jobs) + 1
        job = {"id": jid, "task": task, "status": "running", "result": "", "stop": threading.Event()}
        jobs.append(job)
    bcfg = replace(cfg, plugins=True, plugin_names=frozenset(set(cfg.plugin_names) | {"browser_mcp"}))

    def worker():
        host = m.Host(bcfg).load()
        try:
            b_plugin = host.plugins.get("browser_mcp")
            if b_plugin and hasattr(b_plugin, "stop_event"):
                b_plugin.stop_event = job["stop"]
            agent = m.ReAct(bcfg, m.LLM(bcfg, m.Meter()), host.build(), host)
            ans = agent.run(f"Use browser_run to complete this browser task and report the verified result: {task}")
            job["status"] = "took_over" if job["stop"].is_set() else "done"
            job["result"] = ans
            print(f"\n{C}✓ [browser #{jid}] {job['status']}:{R} {ans.splitlines()[-1][:140]}\n{B}{C}swades>{R} ", end="", flush=True)
        except Exception as exc:
            job["status"] = "took_over" if job["stop"].is_set() else "error"
            job["result"] = str(exc)
            print(f"\n{E}✗ [browser #{jid}] {exc}{R}\n{B}{C}swades>{R} ", end="", flush=True)
        finally:
            host.close()

    threading.Thread(target=worker, daemon=True).start()
    return jid


def chat(m, cfg, meter, sessions, replace):
    cfg = _load_prefs(cfg, replace)
    cfg = auto_detect_provider(cfg, replace)
    models_cache = []
    bg_jobs, bg_lock = [], threading.Lock()
    sys.stdout.write(BG + "\033[2J\033[H")
    sys.stdout.flush()
    _banner(cfg)
    if (not cfg.model or not cfg.key) and sys.stdin.isatty():
        cfg = run_setup_wizard(cfg, replace)
    state, orig_say = None, m.say
    sp = _Spinner()
    def ui_say(text):
        sp.clear()
        for line in str(text).splitlines():
            if not (line.startswith("plugin ") and " skipped: " in line):
                print(_fmt_event(line), flush=True)
    seen_rt_runs = set()
    try:
      while True:
        _poll_tui_routines(cfg, seen_rt_runs)
        try:
            task = input(f"{B}{C}swades>{R} ").strip()
        except (EOFError, KeyboardInterrupt):
            print()
            break
        if not task:
            continue
        if task.startswith("/"):
            cmd, *rest = task.split(None, 1)
            arg = rest[0].strip() if rest else ""
            if cmd in ("/exit", "/quit"):
                break
            if cmd == "/help":
                print(
                    f"{B}{C}Quickstart{R}\n"
                    f"{D}  /setup            Interactive provider & API key setup\n"
                    f"  /clear            Reset conversation session\n"
                    f"  /exit             Quit Swades{R}\n"
                    f"{B}{C}Agent & Models{R}\n"
                    f"{D}  /plan [goal|clear] View, clear, or start a live task plan\n"
                    f"  /provider <name>  groq, openai, openrouter, gemini, ollama\n"
                    f"  /models           List & pick available models\n"
                    f"  /model <#|name>   Select model by number or name\n"
                    f"  /key <api_key>    Validate & save API key\n"
                    f"  /url <base_url>   Set OpenAI-compatible base URL\n"
                    f"  /mode <fast|strict> Toggle fast vs plan+critic\n"
                    f"  /undo             Restore last checkpoint{R}\n"
                    f"{B}{C}Routines & Browser{R}\n"
                    f"{D}  /browser <task>   Run task async in browser_mcp\n"
                    f"  /jobs | /stop     List or take over background /browser jobs\n"
                    f"  /routines         List always-on routines\n"
                    f"  /schedule <mode> <spec> <prompt>  Create a routine\n"
                    f"  /routine <run|pause|resume|delete> <id>{R}\n"
                    f"{B}{C}Cross-Device Handoff{R}\n"
                    f"{D}  /login [url] [tok] Pair PC with remote Swades server\n"
                    f"  /handoff <push|list|status|pull [ws_id]|abort> Sync PC ↔ Phone{R}"
                )
            elif cmd == "/setup":
                cfg = run_setup_wizard(cfg, replace)
            elif cmd == "/plan":
                from engine.plan_state import PlanStore
                ps = PlanStore(cfg.home / "plan.json")
                if arg.lower() == "clear":
                    ps.clear_plan()
                    print(f"{G}✓ Plan cleared{R}")
                    continue
                if not arg:
                    cur_p = ps.get_plan()
                    if not cur_p:
                        print(f"{D}  No active plan. Run `/plan <goal>` to create one.{R}")
                    else:
                        print(render_plan_box(cur_p))
                    continue
                task = f"Create a structured upfront plan using plan_task(action='create', steps=[...], start_first=true) and execute step-by-step: {arg}"
            elif cmd == "/login":
                parts = arg.split()
                try:
                    import handoff_cli as hc
                    hc.cmd_login(parts[0] if parts else None, parts[1] if len(parts) > 1 else None)
                except Exception as exc:
                    print(f"{E}✗ {exc}{R}")
            elif cmd == "/handoff":
                parts = arg.split()
                act = parts[0] if parts else "status"
                try:
                    import handoff_cli as hc
                    if act == "push":
                        hc.cmd_push(str(cfg.root), " ".join(parts[1:]), state_dir=str(cfg.home))
                    elif act == "list":
                        hc.cmd_list()
                    elif act == "pull":
                        hc.cmd_pull(str(cfg.root), workspace_id=parts[1] if len(parts) > 1 else None)
                    elif act == "abort":
                        hc.cmd_abort(str(cfg.root))
                    elif act == "resolve":
                        hc.cmd_resolve(str(cfg.root), choice=parts[1] if len(parts) > 1 else None)
                    else:
                        hc.cmd_status(str(cfg.root))
                except Exception as exc:
                    print(f"{E}✗ {exc}{R}")
            elif cmd == "/routines":
                _cmd_routines(cfg)
            elif cmd == "/schedule":
                _cmd_schedule(cfg, arg)
            elif cmd == "/routine":
                _cmd_routine_ctl(arg)
            elif cmd == "/browser":
                if not arg:
                    print(f"{Y}Usage: /browser <task>{R}")
                elif not cfg.model or not cfg.key:
                    print(f"{E}✗ Set /model <name> and /key <api_key> first.{R}")
                else:
                    jid = _start_bg_browser(m, cfg, replace, arg, bg_jobs, bg_lock)
                    print(f"{G}✓ Browser job #{jid} started in background (keep typing; /jobs or /stop){R}")
                continue
            elif cmd == "/jobs":
                with bg_lock:
                    if not bg_jobs:
                        print(f"{D}  No background browser jobs.{R}")
                    for j in bg_jobs:
                        tail = j["result"].splitlines()[-1][:80] if j["result"] else ""
                        print(f"  #{j['id']} [{j['status']}] {j['task'][:45]}" + (f" → {tail}" if tail else ""))
            elif cmd == "/stop":
                stopped = 0
                with bg_lock:
                    for j in bg_jobs:
                        if j["status"] == "running":
                            j["stop"].set()
                            j["status"] = "took_over"
                            stopped += 1
                print(f"{Y}Browser: you took over ({stopped} job{'s' if stopped != 1 else ''} stopped){R}")
            elif cmd == "/clear":
                state = None
                cfg = replace(cfg, session=uuid.uuid4().hex[:8])
                print(f"{G}✓ New session {cfg.session}{R}")
            elif cmd == "/undo":
                try:
                    print(f"{Y}↺ {m.Checkpoints(cfg).restore('')}{R}")
                except m.AgentError as exc:
                    print(f"{E}✗ {exc}{R}")
            elif cmd == "/provider":
                if not arg:
                    print(f"{Y}Current provider: {cfg.provider} — options: {', '.join(m.PROVIDERS)}, ollama{R}")
                else:
                    cfg, models_cache = _set_provider(m, cfg, replace, arg)
            elif cmd == "/models":
                models_cache, err = _fetch_models(cfg.base_url, cfg.key)
                if err:
                    print(f"{E}✗ Cannot fetch models ({err}) — check /key and /url{R}")
                else:
                    _show_models(models_cache)
            elif cmd == "/model":
                if not arg:
                    print(f"{Y}Current model: {cfg.model or '(unset)'} — use /models or /model <#|name>{R}")
                elif arg.lower() in m.PROVIDERS or arg.lower() == "ollama":
                    cfg, models_cache = _set_provider(m, cfg, replace, arg)
                else:
                    if not models_cache and cfg.key:
                        models_cache, _ = _fetch_models(cfg.base_url, cfg.key)
                    if arg.isdigit():
                        idx = int(arg) - 1
                        if 0 <= idx < len(models_cache):
                            arg = models_cache[idx]
                        else:
                            print(f"{E}✗ Invalid choice #{arg} — run /models{R}"); continue
                    elif models_cache and arg not in models_cache:
                        print(f"{E}✗ Model '{arg}' not in {cfg.provider} models — run /models to pick{R}"); continue
                    cfg = replace(cfg, model=arg)
                    _save_prefs(cfg)
                    print(f"{G}✓ Model set to {cfg.model}{R}")
            elif cmd == "/key":
                if not arg:
                    print(f"{Y}Usage: /key <api_key>{R}")
                else:
                    models, err = _fetch_models(cfg.base_url, arg)
                    if err.startswith("HTTP 401") or err.startswith("HTTP 403"):
                        print(f"{E}✗ Invalid API key ({err}) — not saved{R}")
                    elif err:
                        print(f"{E}✗ Key check failed ({err}) — not saved{R}")
                    else:
                        models_cache = models
                        cfg = replace(cfg, key=arg)
                        _save_prefs(cfg)
                        print(f"{G}✓ API key verified ({len(models)} models available){R}")
                        _show_models(models)
            elif cmd == "/url":
                if not arg:
                    print(f"{Y}Current URL: {cfg.base_url or '(default)'} — usage: /url <base_url>{R}")
                else:
                    cfg = replace(cfg, base_url=arg, provider="custom")
                    _save_prefs(cfg)
                    print(f"{G}✓ Base URL set to {cfg.base_url}{R}")
            elif cmd == "/mode":
                if arg.lower() not in ("fast", "strict"):
                    cur = "strict" if os.environ.get("AGENT_STRICT") == "1" else "fast"
                    print(f"{Y}Current mode: {cur} — usage: /mode <fast|strict>{R}")
                else:
                    os.environ["AGENT_STRICT"] = "1" if arg.lower() == "strict" else "0"
                    print(f"{G}✓ Mode set to {arg.lower()}{R}")
            else:
                print(f"{E}✗ Unknown command {cmd} (try /help){R}")
            continue
        if not cfg.model or not cfg.key:
            print(f"{E}✗ Set /model <name> and /key <api_key> first.{R}")
            continue
        m.say = ui_say
        t0 = time.time()
        sp.start()
        host = m.Host(cfg).load()
        try:
            from engine.plan_state import PlanStore
            def _on_plan(p, ct):
                sp.clear()
                if not p:
                    return
                if ct == "create":
                    print("\n" + render_plan_box(p), flush=True)
                else:
                    steps = p.get("steps") or []
                    done = sum(1 for s in steps if s["status"] in ("completed", "skipped"))
                    act = next((s for s in steps if s["status"] == "in_progress"), None)
                    if act:
                        print(f"  \033[1;97m▖ [{done}/{len(steps)}] {act['title']}\033[0m", flush=True)
                    elif p.get("status") == "completed":
                        print("\n" + render_plan_box(p), flush=True)
            ps = PlanStore(cfg.home / "plan.json", on_change=_on_plan)
            agent = m.ReAct(cfg, m.LLM(cfg, meter), host.build(), host, meter=meter, sessions=sessions, plan_store=ps)
            ans = agent.run(task, state)
            sp.stop()
            print(_fmt_answer(ans))
            print(f"{D}  [{time.time() - t0:.1f}s · {meter.prompt + meter.completion} tok · session {cfg.session}]{R}\n")
            state = sessions.load(cfg.session)
        except KeyboardInterrupt:
            sp.stop()
            print(f"\n{Y}⏸ Interrupted (session {cfg.session} intact — send next prompt, /undo, or /exit){R}\n")
        except (m.Halt, m.AgentError, m.ToolError) as exc:
            sp.stop()
            print(f"\n{E}✗ {exc}{R}\n")
        finally:
            sp.stop()
            m.say = orig_say
            host.close()
    finally:
        try:
            import handoff_cli as _hc
            _rem = _hc.load_remote_config()
            if _rem and _rem.get("token"):
                if os.environ.get("SWADES_AUTO_HANDOFF") == "1":
                    _hc.cmd_push(str(cfg.root))
                elif sys.stdin.isatty() and (_hc.load_handoff_state(cfg.root) or state is not None):
                    ans = input(f"\n{C}Push workspace to phone before exiting? [y/N]:{R} ").strip().lower()
                    if ans in ("y", "yes"):
                        _hc.cmd_push(str(cfg.root))
        except Exception:
            pass
        sys.stdout.write("\033[0m")
        sys.stdout.flush()
