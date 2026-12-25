import json, os, re, signal, sqlite3, subprocess, threading, time, urllib.error, urllib.parse, urllib.request, uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from engine.api import EngineAPI
from engine.auth import AuthError, authenticate_headers, validate_startup_security
from engine.routines import RoutineScheduler, RoutineStore
from engine.runner import RunManager, validate_cloud_sandbox
from engine.workspaces import WorkspaceStore
from plugins.connectors.hitl import ApprovalQueue
from plugins.connectors.manager import ConnectorManager
from plugins.connectors.presets import default_presets
from plugins.connectors.vault import TokenVault, generate_pkce

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
_env_path = os.path.join(BASE_DIR, ".env")
if os.path.isfile(_env_path):
    with open(_env_path, "r", encoding="utf-8") as _ef:
        for _line in _ef:
            _line = _line.strip()
            if _line and not _line.startswith("#") and "=" in _line:
                _k, _v = _line.split("=", 1)
                os.environ.setdefault(_k.strip(), _v.strip().strip("'\""))
DB_PATH = os.environ.get("SWADES_DAEMON_DB", os.path.expanduser("~/.swades_daemon.db"))
WORK = os.environ.get("SWADES_DAEMON_ROOT", "/tmp/swades_shared_ws")
DEF_MODEL = os.environ.get("AGENT_MODEL", "gpt-oss:20b")
CUA_MODEL = os.environ.get("SWADES_CUA_MODEL", DEF_MODEL)
BASE_URL = os.environ.get("AGENT_BASE_URL", "http://127.0.0.1:11434/v1")
API_KEY = os.environ.get("AGENT_API_KEY", "local")
PORT = int(os.environ.get("SWADES_PORT", "6081"))
BIND_HOST = os.environ.get("SWADES_BIND_HOST", "127.0.0.1")
os.makedirs(WORK, exist_ok=True)
LOCK = threading.Lock()
ACTIVE = {}
VAULT_HOME = os.environ.get("SWADES_VAULT_HOME", os.path.expanduser("~/.react-agent"))
VAULT = None
HITL = ApprovalQueue()
CONNECTORS = None
WORKSPACES = None
RUNNER = None
ROUTINES = None
ROUTINE_SCHEDULER = None
ENGINE_API = None


def get_engine():
    global WORKSPACES, RUNNER, ROUTINES, ROUTINE_SCHEDULER, ENGINE_API
    if ENGINE_API is None:
        WORKSPACES = WorkspaceStore(BASE_DIR)
        HITL.store_path = WORKSPACES.engine_home / "approvals.json"
        RUNNER = RunManager(WORKSPACES, hitl=HITL, main_script=os.path.join(BASE_DIR, "main.py"), plugin_dir=os.path.join(BASE_DIR, "plugins"))
        HITL.on_event = RUNNER.emit_hitl_event
        ROUTINES = RoutineStore(WORKSPACES, RUNNER)
        ROUTINE_SCHEDULER = RoutineScheduler(ROUTINES)
        ENGINE_API = EngineAPI(WORKSPACES, RUNNER, routines=ROUTINES)
    return ENGINE_API


def get_connectors():
    global VAULT, CONNECTORS
    if CONNECTORS is None:
        VAULT = TokenVault(VAULT_HOME)
        CONNECTORS = ConnectorManager(specs=default_presets(WORK), vault=VAULT, hitl=HITL)
    return CONNECTORS

def db():
    c = sqlite3.connect(DB_PATH, check_same_thread=False)
    c.row_factory = sqlite3.Row
    return c

def init_db():
    with db() as c:
        c.execute("CREATE TABLE IF NOT EXISTS bots(name TEXT PRIMARY KEY, model TEXT, plugins TEXT, role TEXT, memory TEXT)")
        c.execute("CREATE TABLE IF NOT EXISTS jobs(id INTEGER PRIMARY KEY AUTOINCREMENT, user TEXT, bot TEXT, task TEXT, status TEXT, log TEXT, ts REAL)")
        c.execute("CREATE TABLE IF NOT EXISTS routines(id INTEGER PRIMARY KEY AUTOINCREMENT, bot TEXT, task TEXT, interval_sec INT, next_run REAL)")
        for n, m, p, r in [
            ("auto", DEF_MODEL, "auto", "Auto-router: picks @coder, @browser, or @cua"),
            ("coder", DEF_MODEL, "codeact,connectors", "Fast coding & testing bot"),
            ("browser", DEF_MODEL, "browser_mcp,connectors", "Visual Chromium DevTools-MCP browser bot: ALWAYS use browser_run/browser_act/browser_inspect (never web_fetch) so pages open with hybrid perception and live cursor."),
            ("cua", CUA_MODEL, "cua,connectors", "Desktop/canvas vision CUA bot"),
        ]:
            c.execute("INSERT OR IGNORE INTO bots VALUES(?,?,?,?,?)", (n, m, p, r, ""))

def _route(task):
    t = task.lower()
    if any(k in t for k in ("canvas", "desktop", "xdotool", "screenshot", "gui", "cua_")):
        return "cua"
    if "http://" in t or "https://" in t or any(k in t for k in ("web_open", "website", "webpage", "browser", "web_scroll")):
        return "browser"
    return "coder"

ROSTER = "Team: @coder (code/bash/files), @browser (web_open/click/scroll), @cua (desktop/canvas). Delegate on new lines: @bot <task>, or spawn a new roster bot: @spawn <name> <codeact|browser|cua> <task>"
def run_job(job_id, bot_name, task, user="default", hop=0):
    with db() as c:
        b = dict(c.execute("SELECT * FROM bots WHERE name=?", (bot_name,)).fetchone())
    mem = f"\n[Bot Memory]\n{b['memory'][-1200:]}\n" if b["memory"] else ""
    env = os.environ.copy()
    has_ui = bool(env.get("DISPLAY") or env.get("WEB_CDP"))
    plugs = [x.strip() for x in (b["plugins"] or "").split(",") if x.strip()]
    if "connectors" not in plugs:
        plugs.append("connectors")
    env.update({
        "WEB_HEADLESS": env.get("WEB_HEADLESS", "0" if has_ui else "1"),
        "AGENT_FAST": env.get("AGENT_FAST", "1"), "AGENT_CRITIC": env.get("AGENT_CRITIC", "0"),
        "AGENT_BASE_URL": BASE_URL, "AGENT_API_KEY": API_KEY,
        "AGENT_MODEL": b["model"], "AGENT_PLUGINS": ",".join(plugs),
        "AGENT_ROOT": WORK, "AGENT_HOME": VAULT_HOME,
        "PYTHONDONTWRITEBYTECODE": "1", "PYTHONUNBUFFERED": "1",
    })
    p = subprocess.Popen(["python3", "-u", os.path.join(BASE_DIR, "main.py"), f"[{b['role']}] {ROSTER}\nTASK: {task}{mem}"],
                         cwd=WORK, env=env, stdin=subprocess.DEVNULL,
                         stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, bufsize=1)
    with LOCK:
        ACTIVE[job_id] = p
    out = ""
    for line in p.stdout:
        out = (out + line)[-12000:]
        with db() as c:
            c.execute("UPDATE jobs SET log=? WHERE id=?", (out, job_id))
    rc = p.wait()
    st = "done" if rc == 0 else f"exit_{rc}"
    summary = out.strip().splitlines()[-1][:200] if out.strip() else st
    with db() as c:
        c.execute("UPDATE jobs SET status=?, log=? WHERE id=?", (st, out, job_id))
        old_mem = c.execute("SELECT memory FROM bots WHERE name=?", (bot_name,)).fetchone()["memory"]
        new_mem = (old_mem + f"\n- {task[:80]} -> {summary}")[-4000:]
        c.execute("UPDATE bots SET memory=? WHERE name=?", (new_mem, bot_name))
        known = {r["name"] for r in c.execute("SELECT name FROM bots WHERE name!='auto'")}
    with LOCK:
        ACTIVE.pop(job_id, None)
    if hop < 2:
        for name, plug, sub in re.findall(r"(?m)^@spawn\s+([a-z0-9_-]+)\s+(codeact|browser|cua)\s+(.+)$", out):
            with db() as c:
                c.execute("INSERT OR IGNORE INTO bots VALUES(?,?,?,?,?)",
                          (name, CUA_MODEL if plug == "cua" else DEF_MODEL, plug, f"Dynamic {plug} specialist", ""))
            enqueue(name, sub.strip(), user, hop + 1)
        for target, sub in re.findall(r"(?m)^@([a-z0-9_-]+)\s+(.+)$", out):
            if target in known and target != bot_name:
                enqueue(target, sub.strip(), user, hop + 1)

def enqueue(bot, task, user="default", hop=0):
    if bot == "auto":
        bot = _route(task)
    with db() as c:
        cur = c.execute("INSERT INTO jobs(user,bot,task,status,log,ts) VALUES(?,?,?,?,?,?)", (user, bot, task, "running", "", time.time()))
        jid = cur.lastrowid
    threading.Thread(target=run_job, args=(jid, bot, task, user, hop), daemon=True).start()
    return jid

def scheduler():
    while True:
        now = time.time()
        with db() as c:
            due = c.execute("SELECT * FROM routines WHERE next_run<=?", (now,)).fetchall()
            for r in due:
                c.execute("UPDATE routines SET next_run=? WHERE id=?", (now + r["interval_sec"], r["id"]))
                enqueue(r["bot"], r["task"])
        time.sleep(2)

HTML = r"""<!doctype html><html><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><title>Swades AI</title>
<style>
:root{--bg:#0b0b0d;--panel:#121215;--card:#18181c;--card2:#1f1f24;--border:rgba(255,255,255,.08);--text:#f4f4f6;--muted:#8e8e98;--accent:#d97736;--aura:rgba(217,119,54,.24);--ok:#22c55e;--bad:#ef4444;--warn:#f59e0b}
*{box-sizing:border-box;margin:0;padding:0}
html,body{width:100%;height:100%;overflow:hidden;background:radial-gradient(circle at 1px 1px,rgba(255,255,255,.06) 1px,transparent 0) 0 0/22px 22px var(--bg);font-family:Inter,system-ui,-apple-system,sans-serif;color:var(--text)}
#app{display:flex;align-items:center;justify-content:center;padding:16px 16px 76px;width:100%;height:100%}
.panel{background:var(--panel);border:1px solid var(--border);border-radius:26px;display:none;flex-direction:column;width:100%;max-width:520px;height:100%;min-width:0;min-height:0;overflow:hidden;position:relative;box-shadow:0 24px 60px rgba(0,0,0,.6)}
.panel.active{display:flex}
.p-head{display:flex;align-items:center;justify-content:space-between;padding:14px 16px 10px;border-bottom:1px solid rgba(255,255,255,.05);flex-shrink:0}
.p-tag{display:flex;align-items:center;gap:7px;font-size:11px;font-weight:700;letter-spacing:.1em;text-transform:uppercase;color:#d4d4dc}
.dot{width:7px;height:7px;border-radius:50%;background:var(--accent);box-shadow:0 0 8px var(--accent);display:inline-block;flex-shrink:0}
.dot.ok{background:var(--ok);box-shadow:0 0 8px var(--ok)}
.dot.bad{background:var(--bad);box-shadow:0 0 8px var(--bad)}
.icon-btn{width:30px;height:30px;border-radius:50%;border:1px solid var(--border);background:var(--card);color:var(--text);display:inline-flex;align-items:center;justify-content:center;cursor:pointer;font-size:12px;flex-shrink:0}
.icon-btn:hover{border-color:rgba(255,255,255,.2)}
.pill-btn{padding:6px 12px;border-radius:999px;border:1px solid var(--border);background:var(--card);color:var(--text);font-size:11px;font-weight:600;cursor:pointer;display:inline-flex;align-items:center;gap:6px;white-space:nowrap}
.pill-btn.white{background:#f5f5f7;color:#0b0b0d;border-color:#f5f5f7;font-weight:700}
.pill-btn.stop{background:rgba(239,68,68,.16);border-color:rgba(239,68,68,.45);color:#fca5a5}
.scroll{flex:1;overflow-y:auto;overflow-x:hidden;padding:14px 16px;display:flex;flex-direction:column;gap:12px;min-width:0}
.scroll::-webkit-scrollbar{width:5px}.scroll::-webkit-scrollbar-thumb{background:rgba(255,255,255,.12);border-radius:99px}
.sec-row{display:flex;align-items:center;justify-content:space-between;font-size:10px;font-weight:700;letter-spacing:.09em;text-transform:uppercase;color:var(--muted)}
.sub-muted{font-size:11px;color:var(--muted)}
.avatar-strip{display:flex;gap:12px;overflow-x:auto;padding-bottom:4px;flex-shrink:0}
.av-item{display:flex;flex-direction:column;align-items:center;gap:5px;cursor:pointer;min-width:52px}
.av-circle{width:46px;height:46px;border-radius:50%;background:radial-gradient(circle at 30% 30%,rgba(255,255,255,.18),#18181c 72%);border:1.5px solid var(--border);display:flex;align-items:center;justify-content:center;font-weight:700;font-size:15px;color:#fff;position:relative;transition:.15s}
.av-item.active .av-circle{border-color:var(--accent);box-shadow:0 0 18px var(--aura)}
.av-item span{font-size:11px;color:#d4d4dc;max-width:58px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.thread-card{display:flex;align-items:center;gap:10px;padding:11px 12px;border-radius:16px;background:var(--card);border:1px solid var(--border);cursor:pointer;transition:.15s;min-width:0}
.thread-card:hover,.thread-card.active{border-color:rgba(217,119,54,.55);background:linear-gradient(135deg,rgba(217,119,54,.1),var(--card))}
.thread-meta{flex:1;min-width:0}
.thread-top{display:flex;align-items:center;justify-content:space-between;gap:6px}
.thread-name{font-size:13px;font-weight:600;display:flex;align-items:center;gap:5px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.thread-prev{font-size:11px;color:var(--muted);overflow:hidden;text-overflow:ellipsis;white-space:nowrap;margin-top:2px}
.agent-bar{display:flex;align-items:center;justify-content:space-between;gap:10px;padding:12px 16px;border-bottom:1px solid rgba(255,255,255,.05);background:linear-gradient(180deg,rgba(255,255,255,.02),transparent);flex-shrink:0}
.agent-id{display:flex;align-items:center;gap:10px;min-width:0}
.agent-status{font-size:10px;letter-spacing:.08em;text-transform:uppercase;color:var(--muted);margin-top:2px}
.time-div{align-self:center;font-size:10px;letter-spacing:.1em;color:var(--muted);text-transform:uppercase;margin:4px 0}
.msg-group{display:flex;flex-direction:column;gap:6px;max-width:86%;min-width:0}
.msg-group.user{align-self:flex-end;align-items:flex-end}
.msg-group.agent{align-self:flex-start;align-items:flex-start}
.bubble{padding:12px 15px;border-radius:18px;font-size:13px;line-height:1.5;white-space:pre-wrap;word-break:break-word;max-width:100%}
.msg-group.agent .bubble{background:var(--card);border:1px solid var(--border);color:#ececf0;border-bottom-left-radius:6px}
.msg-group.user .bubble{background:#f5f5f7;color:#0b0b0d;font-weight:500;border-bottom-right-radius:6px}
.msg-time{font-size:10px;color:var(--muted);padding:0 4px}
.sub-card{margin-top:8px;padding:9px 11px;border-radius:12px;background:rgba(0,0,0,.35);border:1px solid var(--border);display:flex;flex-direction:column;gap:6px;font-size:12px}
.sub-card-row{display:flex;align-items:center;justify-content:space-between;gap:8px}
.badge{font-size:9px;font-weight:800;letter-spacing:.07em;padding:2px 7px;border-radius:6px;text-transform:uppercase}
.badge.crit{background:rgba(239,68,68,.2);color:#f87171}
.badge.pend{background:rgba(255,255,255,.08);color:#a1a1aa}
.badge.ok{background:rgba(34,197,94,.18);color:#4ade80}
.trace-det{background:rgba(0,0,0,.35);border:1px solid var(--border);border-radius:12px;padding:8px 10px;font-size:11px;color:var(--muted);max-width:100%}
.trace-det pre{margin-top:6px;white-space:pre-wrap;word-break:break-word;font-family:ui-monospace,monospace;color:#c4c4cc}
.live-line{display:flex;align-items:center;gap:7px;padding:6px 16px 2px;font-size:10px;font-weight:700;letter-spacing:.08em;text-transform:uppercase;color:var(--muted);flex-shrink:0}
.chips{display:flex;gap:6px;overflow-x:auto;padding:6px 16px;flex-shrink:0}
.chip{padding:6px 11px;border-radius:999px;border:1px solid var(--border);background:var(--card);color:#d4d4dc;font-size:11px;cursor:pointer;white-space:nowrap;flex-shrink:0}
.chip.active{border-color:var(--accent);color:#fff;background:rgba(217,119,54,.18)}
.comp-wrap{padding:6px 14px 14px;flex-shrink:0}
.comp-pill{display:flex;align-items:center;gap:8px;background:var(--card);border:1px solid var(--border);border-radius:999px;padding:5px 6px 5px 12px}
.comp-pill textarea{flex:1;background:transparent;border:0;outline:0;color:var(--text);font:inherit;font-size:13px;resize:none;height:22px;max-height:76px;line-height:22px;min-width:0}
.send-circle{width:34px;height:34px;border-radius:50%;border:0;background:#f5f5f7;color:#0b0b0d;font-weight:800;font-size:15px;cursor:pointer;display:flex;align-items:center;justify-content:center;flex-shrink:0}
.send-circle.stop{background:var(--bad);color:#fff}
.maker-hero{display:flex;flex-direction:column;align-items:center;text-align:center;padding:12px 0 8px;background:radial-gradient(circle at 50% 35%,var(--aura),transparent 65%)}
.orb{width:84px;height:84px;border-radius:50%;background:radial-gradient(circle at 35% 30%,#fff 0%,#93c5fd 22%,#1d4ed8 60%,#09090b 100%);border:2px solid rgba(255,255,255,.15);box-shadow:0 0 36px var(--aura);display:flex;align-items:center;justify-content:center;font-size:28px;font-weight:800;color:#fff;margin-bottom:10px}
.arch-bar{display:grid;grid-template-columns:repeat(4,1fr);gap:8px;background:var(--card);border:1px solid var(--border);border-radius:999px;padding:5px}
.arch-btn{height:36px;border-radius:999px;border:0;background:transparent;color:var(--muted);cursor:pointer;font-size:14px;font-weight:700}
.arch-btn.active{background:#f5f5f7;color:#0b0b0d}
.swatches{display:flex;justify-content:space-between;gap:8px;padding:8px 10px;background:var(--card);border:1px solid var(--border);border-radius:999px}
.swatch{width:28px;height:28px;border-radius:50%;border:2px solid transparent;cursor:pointer}
.swatch.active{border-color:#fff;transform:scale(1.08)}
.field-pill{display:flex;align-items:center;gap:8px;background:var(--card);border:1px solid var(--border);border-radius:14px;padding:8px 11px}
.field-pill input,.field-pill select{flex:1;background:transparent;border:0;outline:0;color:var(--text);font:inherit;font-size:12px;min-width:0}
.field-pill select option{background:#121215;color:#f4f4f6}
.cta-white{width:100%;padding:11px;border-radius:999px;border:0;background:#f5f5f7;color:#0b0b0d;font-weight:700;font-size:13px;cursor:pointer}
.dock{display:flex;align-self:center;background:var(--card2);border:1px solid var(--border);border-radius:999px;padding:5px;gap:6px;position:fixed;bottom:14px;left:50%;transform:translateX(-50%);z-index:45;box-shadow:0 12px 30px rgba(0,0,0,.65)}
.dock button{padding:8px 16px;border-radius:999px;border:0;background:transparent;color:var(--muted);font-size:12px;font-weight:700;cursor:pointer}
.dock button.active{background:#f5f5f7;color:#0b0b0d}
.sched-pop{display:none;padding:8px 16px;gap:8px;align-items:center;border-top:1px solid rgba(255,255,255,.05);background:rgba(0,0,0,.25)}
.sched-pop.open{display:flex}
#vncModal{display:none;position:fixed;inset:20px;background:#000;border:1px solid var(--accent);border-radius:18px;z-index:60;flex-direction:column;overflow:hidden}
#vncModal.open{display:flex}
#vncModal iframe{flex:1;border:0;width:100%}
@media (max-width:600px){
  #app{padding:6px 6px 68px}
  .panel{max-width:100%;border-radius:20px}
}
</style></head><body>
<div id="app">
  <aside class="panel" id="panelChats">
    <div class="p-head">
      <div class="p-tag"><span class="dot"></span><span>CHATS</span></div>
      <div style="display:flex;gap:6px">
        <button class="icon-btn" id="vncBtn" title="Live Desktop">🖥</button>
        <button class="icon-btn" id="mobUserBtn" title="Active User">👤</button>
      </div>
    </div>
    <div class="scroll">
      <div>
        <div style="font-size:22px;font-weight:700;letter-spacing:-.02em">Chats</div>
        <div class="sub-muted" id="nodesCount">0 active intelligent nodes</div>
      </div>
      <div class="avatar-strip" id="avatarStrip"></div>
      <div class="sec-row"><span>DIRECT THREADS</span><span style="color:var(--accent)">Encrypted</span></div>
      <div id="threadsList" style="display:flex;flex-direction:column;gap:8px"></div>
      <div class="sec-row" style="margin-top:4px"><span>CONNECTORS</span><span id="connSummary">0 ready</span></div>
      <div id="connectors" style="display:flex;flex-direction:column;gap:7px"></div>
    </div>
    <div style="padding:12px 16px;border-top:1px solid rgba(255,255,255,.05)">
      <button class="cta-white" id="newChatBtn">+ New Chat</button>
    </div>
  </aside>

  <main class="panel active" id="panelSession">
    <div class="p-head">
      <div style="display:flex;align-items:center;gap:8px">
        <button class="icon-btn" id="backChatsBtn" title="Threads">←</button>
        <div class="p-tag"><span class="dot" id="sessionDot"></span><span>AGENT SESSION</span></div>
      </div>
      <div style="display:flex;align-items:center;gap:6px">
        <input id="user" value="soham" style="width:76px;background:var(--card);border:1px solid var(--border);border-radius:999px;padding:4px 10px;color:var(--text);font-size:11px;text-align:center" title="User profile">
      </div>
    </div>
    <div class="agent-bar">
      <div class="agent-id">
        <div class="av-circle" id="activeOrb" style="width:40px;height:40px;font-size:14px">A</div>
        <div style="min-width:0">
          <div style="font-size:14px;font-weight:700;display:flex;align-items:center;gap:6px"><span id="activeBotName">auto</span><span class="dot" id="statusDot"></span></div>
          <div class="agent-status" id="st">IDLE • NEURAL LINK ACTIVE</div>
        </div>
      </div>
      <div style="display:flex;gap:6px;align-items:center">
        <button class="pill-btn" id="schedToggleBtn">⏱ Routine</button>
        <button class="pill-btn stop" id="stopBtn">■ Stop</button>
      </div>
    </div>
    <div class="scroll" id="chat"></div>
    <div class="live-line"><span class="dot" id="liveDot"></span><span id="liveText">AUTO IS IDLE • SYNCHRONIZED</span></div>
    <div class="chips" id="routeChips"></div>
    <div class="sched-pop" id="schedPop">
      <span class="sub-muted">Every (s):</span>
      <input id="sec" type="number" value="300" style="width:74px;background:var(--card);border:1px solid var(--border);border-radius:8px;padding:4px 8px;color:var(--text);font-size:12px">
      <button class="pill-btn white" id="schedBtn">Schedule Task</button>
    </div>
    <div class="comp-wrap">
      <div class="comp-pill">
        <button class="icon-btn" id="makerJumpBtn" title="Configure Agent" style="width:28px;height:28px;border:0">✦</button>
        <textarea id="task" placeholder="Ask Swades anything…"></textarea>
        <button class="send-circle" id="runBtn" title="Send">↑</button>
      </div>
    </div>
  </main>

  <aside class="panel" id="panelMaker">
    <div class="p-head">
      <div class="p-tag"><span class="dot"></span><span>AGENT MAKER</span></div>
      <button class="icon-btn" id="refreshModelsBtn" title="Refresh Models">↻</button>
    </div>
    <div class="scroll">
      <div style="display:flex;align-items:center;justify-content:space-between">
        <span style="font-size:16px;font-weight:700">Configure Agent</span>
        <span class="badge pend">V2.4</span>
      </div>
      <div class="maker-hero">
        <div class="orb" id="makerOrb">A</div>
        <div style="font-size:22px;font-weight:700" id="makerName">auto</div>
        <div class="sub-muted" id="makerRole">Companion Intelligence</div>
      </div>
      <div class="sec-row"><span>PERSONALITY ARCHETYPE</span><span id="archLabel" style="color:#d4d4dc">Auto Router</span></div>
      <div class="arch-bar" id="archBar"></div>
      <div class="sec-row"><span>AURA COLOR</span><span id="auraLabel" style="color:#d4d4dc">Shiny Copper</span></div>
      <div class="swatches" id="auraSwatches"></div>
      <div class="sec-row"><span>MODEL SELECTION</span><span id="modelBadge" class="sub-muted">loading…</span></div>
      <div class="field-pill"><select id="modelSelect"></select></div>
      <div class="field-pill"><input id="botModel" placeholder="Custom model override (optional)"></div>
      <button class="cta-white" id="saveModelBtn">Apply Agent Model →</button>
      <div class="sec-row" style="margin-top:4px"><span>ROUTINES</span><span class="sub-muted">Scheduler</span></div>
      <div id="routines" class="sub-card" style="color:var(--muted)">None</div>
      <div class="sec-row"><span>MEMORY & TELEMETRY</span><span class="sub-muted" id="memBytes">0B</span></div>
      <div id="mem" class="sub-card" style="max-height:90px;overflow:auto;color:#c4c4cc">(empty)</div>
      <div id="rawLog" class="sub-card" style="max-height:110px;overflow:auto;font-family:ui-monospace,monospace;font-size:11px;color:var(--muted)">Ready.</div>
    </div>
  </aside>
</div>

<div class="dock" id="mobDock">
  <button data-tab="panelChats" id="dockChats">💬 Chats</button>
  <button data-tab="panelSession" id="dockSession" class="active">⚡ Session</button>
  <button data-tab="panelMaker" id="dockMaker">✦ Agent</button>
</div>

<div id="vncModal">
  <div class="p-head"><b>Live Desktop (noVNC)</b><button class="pill-btn" id="closeVncBtn">Close</button></div>
  <iframe id="vncFrame"></iframe>
</div>

<script>
const $ = (id) => document.getElementById(id);
const chatEl = $("chat"), avatarStripEl = $("avatarStrip"), threadsEl = $("threadsList"), connsEl = $("connectors");
const routinesEl = $("routines"), memEl = $("mem"), memBytesEl = $("memBytes"), rawLogEl = $("rawLog");
const stEl = $("st"), liveTextEl = $("liveText"), liveDotEl = $("liveDot"), statusDotEl = $("statusDot"), sessionDotEl = $("sessionDot");
const activeBotNameEl = $("activeBotName"), activeOrbEl = $("activeOrb"), makerOrbEl = $("makerOrb"), makerNameEl = $("makerName"), makerRoleEl = $("makerRole");
const modelBadgeEl = $("modelBadge"), modelSelectEl = $("modelSelect"), botModelEl = $("botModel"), routeChipsEl = $("routeChips");
const taskEl = $("task"), userEl = $("user"), secEl = $("sec"), nodesCountEl = $("nodesCount"), connSummaryEl = $("connSummary");

let curBot = "auto", selJob = null, lastBot = "";
let lastData = { bots: [], jobs: [], routines: [] }, lastConns = [], lastApprovals = [], availableModels = [];

const ARCHS = [
  { id: "auto", icon: "✦", label: "Auto Router", role: "Adaptive Orchestrator" },
  { id: "coder", icon: "</>", label: "Systems Coder", role: "Code & Patch Engine" },
  { id: "browser", icon: "◎", label: "Browser Agent", role: "Live Web Automation" },
  { id: "cua", icon: "▣", label: "Desktop CUA", role: "OS & Vision Control" },
];
const AURAS = [
  { name: "Cobalt Blue", color: "#2563eb", glow: "rgba(37,99,235,.28)" },
  { name: "Shiny Copper", color: "#d97736", glow: "rgba(217,119,54,.26)" },
  { name: "Solar Gold", color: "#eab308", glow: "rgba(234,179,8,.24)" },
  { name: "Periwinkle", color: "#93c5fd", glow: "rgba(147,197,253,.24)" },
  { name: "Coral Rose", color: "#fda4af", glow: "rgba(253,164,175,.24)" },
];

function el(tag, cls, text) {
  const n = document.createElement(tag);
  if (cls) n.className = cls;
  if (text !== undefined) n.textContent = text;
  return n;
}

function showPanel(panelId) {
  for (const id of ["panelChats", "panelSession", "panelMaker"]) $(id).classList.toggle("active", id === panelId);
  for (const b of document.querySelectorAll("#mobDock button")) b.classList.toggle("active", b.dataset.tab === panelId);
  const hashMap = { panelChats: "#chats", panelSession: "#session", panelMaker: "#maker" };
  if (hashMap[panelId] && location.hash !== hashMap[panelId]) history.replaceState(null, "", hashMap[panelId]);
}
for (const b of document.querySelectorAll("#mobDock button")) b.onclick = () => showPanel(b.dataset.tab);
$("backChatsBtn").onclick = () => showPanel("panelChats");
$("makerJumpBtn").onclick = () => showPanel("panelMaker");
const initHash = { "#chats": "panelChats", "#session": "panelSession", "#maker": "panelMaker" }[location.hash];
if (initHash) showPanel(initHash);

function setAura(a) {
  document.documentElement.style.setProperty("--accent", a.color);
  document.documentElement.style.setProperty("--aura", a.glow);
  $("auraLabel").textContent = a.name;
  for (const sw of $("auraSwatches").children) sw.classList.toggle("active", sw.dataset.name === a.name);
}

for (const a of AURAS) {
  const s = el("button", "swatch" + (a.name === "Shiny Copper" ? " active" : ""));
  s.type = "button";
  s.dataset.name = a.name;
  s.style.background = a.color;
  s.onclick = () => setAura(a);
  $("auraSwatches").appendChild(s);
}

function pick(b) {
  curBot = b;
  const init = b.slice(0, 1).toUpperCase();
  activeBotNameEl.textContent = b;
  activeOrbEl.textContent = init;
  makerOrbEl.textContent = init;
  makerNameEl.textContent = b;
  const arch = ARCHS.find((x) => x.id === b) || ARCHS[0];
  makerRoleEl.textContent = arch.role;
  $("archLabel").textContent = arch.label;
  taskEl.placeholder = `Ask ${b} anything…`;
  renderBots();
  renderChips();
  renderArchs();
}

function renderArchs() {
  const bar = $("archBar");
  bar.textContent = "";
  for (const a of ARCHS) {
    const btn = el("button", "arch-btn" + (a.id === curBot ? " active" : ""), a.icon);
    btn.type = "button";
    btn.title = a.label;
    btn.onclick = () => pick(a.id);
    bar.appendChild(btn);
  }
}

function renderChips() {
  routeChipsEl.textContent = "";
  const names = (lastData.bots.length ? lastData.bots.map((b) => b.name) : ["auto", "coder", "browser", "cua"]);
  for (const name of names) {
    const c = el("button", "chip" + (name === curBot ? " active" : ""), "@" + name);
    c.type = "button";
    c.onclick = () => pick(name);
    routeChipsEl.appendChild(c);
  }
  const sp = el("button", "chip", "+ @spawn worker");
  sp.type = "button";
  sp.onclick = () => { taskEl.value = (taskEl.value ? taskEl.value + " " : "") + "@spawn worker browser "; taskEl.focus(); };
  routeChipsEl.appendChild(sp);
}

function syncModelSelect(modelName) {
  modelSelectEl.textContent = "";
  const list = Array.from(new Set([...(availableModels || []), ...(modelName ? [modelName] : [])]));
  for (const m of list) {
    const opt = document.createElement("option");
    opt.value = m;
    opt.textContent = m;
    if (m === modelName) opt.selected = true;
    modelSelectEl.appendChild(opt);
  }
  modelBadgeEl.textContent = modelName || "unset";
}

function renderBots() {
  avatarStripEl.textContent = "";
  threadsEl.textContent = "";
  nodesCountEl.textContent = `${lastData.bots.length} active intelligent nodes`;

  for (const b of lastData.bots) {
    const av = el("div", "av-item" + (b.name === curBot ? " active" : ""));
    av.append(el("div", "av-circle", b.name.slice(0, 1).toUpperCase()), el("span", "", b.name));
    av.onclick = () => { pick(b.name); showPanel("panelSession"); };
    avatarStripEl.appendChild(av);

    const lastJ = lastData.jobs.find((j) => j.bot === b.name);
    const card = el("div", "thread-card" + (b.name === curBot ? " active" : ""));
    const circle = el("div", "av-circle", b.name.slice(0, 1).toUpperCase());
    circle.style.width = "40px"; circle.style.height = "40px"; circle.style.fontSize = "14px"; circle.style.flexShrink = "0";
    const meta = el("div", "thread-meta");
    const top = el("div", "thread-top");
    const nm = el("div", "thread-name");
    nm.append(el("span", "", b.name), el("span", "dot"));
    const tm = el("span", "sub-muted", lastJ ? lastJ.status : b.model.split("/").pop());
    top.append(nm, tm);
    const prev = el("div", "thread-prev", lastJ ? lastJ.task : `${b.model} • ${b.plugins}`);
    meta.append(top, prev);
    card.append(circle, meta);
    card.onclick = () => { pick(b.name); if (lastJ) selJob = lastJ.id; showPanel("panelSession"); };
    threadsEl.appendChild(card);
  }

  const cur = lastData.bots.find((b) => b.name === curBot);
  if (cur && curBot !== lastBot) {
    botModelEl.value = "";
    syncModelSelect(cur.model);
    lastBot = curBot;
  } else if (cur) {
    modelBadgeEl.textContent = cur.model;
  }
  memEl.textContent = (cur && cur.memory) || "(empty)";
  memBytesEl.textContent = cur ? `${cur.mem_bytes}B` : "0B";
}

function renderConnectors() {
  connsEl.textContent = "";
  const readyN = lastConns.filter((c) => c.status === "connected" || c.status === "ready").length;
  connSummaryEl.textContent = `${readyN}/${lastConns.length} ready`;
  const priority = ["netuark", "google_workspace", "github", "notion", "linear", "memory", "fetch", "chrome_devtools"];
  const sorted = [...lastConns].sort((a, b) => {
    const ia = priority.indexOf(a.id), ib = priority.indexOf(b.id);
    if (ia !== -1 || ib !== -1) return (ia === -1 ? 999 : ia) - (ib === -1 ? 999 : ib);
    return a.id.localeCompare(b.id);
  });
  for (const c of sorted.slice(0, 8)) {
    const card = el("div", "thread-card");
    card.style.flexDirection = "column"; card.style.alignItems = "stretch"; card.style.gap = "6px"; card.style.cursor = "default";
    const top = el("div", "thread-top");
    const isOk = c.status === "connected" || c.status === "ready";
    top.append(el("b", "", c.name || c.id), el("span", "badge " + (isOk ? "ok" : (c.status === "error" ? "crit" : "pend")), c.status));
    const sub = el("div", "sub-muted", `${c.transport} • ${c.auth_type} • ${c.tools} tools`);
    const act = el("div", "");
    act.style.display = "flex"; act.style.gap = "6px"; act.style.flexWrap = "wrap";
    if (c.auth_type === "oauth2" || c.auth_type === "oauth2_pkce") {
      const btn = el("button", "pill-btn", c.status === "connected" ? "Reconnect" : "Connect");
      btn.onclick = async () => {
        const r = await fetch(`/api/connectors/${encodeURIComponent(c.id)}/auth/start`, {
          method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ user: userEl.value || "default" })
        }).then((x) => x.json());
        if (r.authorize_url) window.open(r.authorize_url, "_blank", "noopener,noreferrer");
        else if (r.error) alert(r.error);
      };
      act.appendChild(btn);
    }
    if (c.auth_type === "api_key") {
      const btn = el("button", "pill-btn", "Set Key");
      btn.onclick = async () => {
        const k = prompt(`Enter API key for ${c.name || c.id}:`);
        if (k) {
          await fetch(`/api/connectors/${encodeURIComponent(c.id)}/key`, {
            method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ user: userEl.value || "default", api_key: k })
          });
          pollAll();
        }
      };
      act.appendChild(btn);
    }
    if (c.status === "connected" || c.auth_required) {
      const dis = el("button", "pill-btn stop", "Disconnect");
      dis.onclick = async () => {
        await fetch(`/api/connectors/${encodeURIComponent(c.id)}/disconnect?user=${encodeURIComponent(userEl.value || "default")}`, { method: "DELETE" });
        pollAll();
      };
      act.appendChild(dis);
    }
    card.append(top, sub, act);
    connsEl.appendChild(card);
  }
}

function splitTrace(raw) {
  const lines = (raw || "").split("\n"), trace = [], ans = [];
  let inTrace = true;
  for (const l of lines) {
    if (inTrace && (/^(checkpoint |mode=|=== cycle |\[[0-9]+\] |  |ledger |tokens=|\s*$)/.test(l))) trace.push(l);
    else { inTrace = false; ans.push(l); }
  }
  return { trace: trace.join("\n").trim(), ans: ans.join("\n").trim() };
}

function renderChat() {
  const nearBottom = chatEl.scrollHeight - chatEl.scrollTop - chatEl.clientHeight < 60;
  chatEl.textContent = "";
  const ordered = [...lastData.jobs].reverse();
  if (!ordered.length && !lastApprovals.length) {
    chatEl.appendChild(el("div", "time-div", "TODAY • READY"));
    const g = el("div", "msg-group agent");
    g.appendChild(el("div", "bubble", "Hello! I've synced your workspace, models, and MCP connectors. Where should we begin?"));
    chatEl.appendChild(g);
    return;
  }
  chatEl.appendChild(el("div", "time-div", "TODAY • ACTIVE THREAD"));
  for (const j of ordered) {
    const ug = el("div", "msg-group user");
    ug.append(el("div", "bubble", j.task), el("div", "msg-time", `@${j.bot} ✓`));
    chatEl.appendChild(ug);

    const ag = el("div", "msg-group agent");
    const parsed = splitTrace(j.log || "");
    if (parsed.ans) {
      ag.appendChild(el("div", "bubble", parsed.ans));
    } else if (j.status === "running") {
      ag.appendChild(el("div", "bubble", "Working on your request…"));
    }
    if (parsed.trace) {
      const det = document.createElement("details");
      det.className = "trace-det";
      if (!parsed.ans) det.open = true;
      det.appendChild(el("summary", "", `Execution Trace #${j.id} • ${j.status.toUpperCase()}`));
      det.appendChild(el("pre", "", parsed.trace));
      ag.appendChild(det);
    }
    ag.appendChild(el("div", "msg-time", `#${j.id} • ${j.status}`));
    chatEl.appendChild(ag);
  }
  for (const a of lastApprovals) {
    const ag = el("div", "msg-group agent");
    const b = el("div", "bubble");
    b.appendChild(el("div", "", `Approval required before executing ${a.connector}.${a.tool}:`));
    const sc = el("div", "sub-card");
    const sr = el("div", "sub-card-row");
    sr.append(el("b", "", `${a.connector}.${a.tool}`), el("span", "badge crit", a.kind || "CRITICAL"));
    const pre = el("pre", "", JSON.stringify(a.arguments, null, 2));
    pre.style.fontFamily = "ui-monospace,monospace"; pre.style.fontSize = "11px"; pre.style.whiteSpace = "pre-wrap";
    const row = el("div", "");
    row.style.display = "flex"; row.style.gap = "6px"; row.style.marginTop = "4px";
    const okBtn = el("button", "pill-btn white", "Approve");
    okBtn.onclick = () => resolveHitl(a.action_id, "approve");
    const edBtn = el("button", "pill-btn", "Edit");
    edBtn.onclick = () => {
      const raw = prompt("Edit JSON arguments:", JSON.stringify(a.arguments));
      if (raw) { try { resolveHitl(a.action_id, "edit", JSON.parse(raw)); } catch { alert("Invalid JSON"); } }
    };
    const rejBtn = el("button", "pill-btn stop", "Reject");
    rejBtn.onclick = () => resolveHitl(a.action_id, "reject");
    row.append(okBtn, edBtn, rejBtn);
    sc.append(sr, pre, row);
    b.appendChild(sc);
    ag.appendChild(b);
    chatEl.appendChild(ag);
  }
  if (nearBottom) chatEl.scrollTop = chatEl.scrollHeight;
}

async function resolveHitl(aid, decision, args) {
  await fetch(`/api/approvals/${encodeURIComponent(aid)}/resolve`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(args ? { decision, arguments: args } : { decision }),
  });
  pollAll();
}

async function loadModels() {
  try {
    const r = await fetch("/api/models").then((x) => x.json());
    availableModels = r.models || [];
    const cur = lastData.bots.find((b) => b.name === curBot);
    syncModelSelect((cur && cur.model) || r.default || "");
  } catch {}
}

async function saveModel() {
  const m = (botModelEl.value.trim() || modelSelectEl.value || "").trim();
  if (!m) return;
  await fetch("/model", { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ bot: curBot, model: m }) });
  botModelEl.value = "";
  lastBot = "";
  pollAll();
}

async function go() {
  const text = taskEl.value.trim();
  if (!text) return;
  taskEl.value = "";
  selJob = null;
  await fetch("/run", { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ user: userEl.value || "default", bot: curBot, task: text }) });
  pollAll();
}

async function sched() {
  if (!taskEl.value.trim()) return;
  await fetch("/routine", { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ bot: curBot, task: taskEl.value.trim(), interval_sec: +secEl.value }) });
  $("schedPop").classList.remove("open");
  pollAll();
}

let lastSnapshotSig = "";
async function pollAll() {
  const [stRes, connRes, appRes] = await Promise.all([
    fetch("/status").then((x) => x.json()).catch(() => null),
    fetch("/api/connectors").then((x) => x.json()).catch(() => ({ connectors: [] })),
    fetch("/api/approvals").then((x) => x.json()).catch(() => ({ approvals: [] })),
  ]);
  if (!stRes) return;
  lastData = stRes;
  lastConns = connRes.connectors || [];
  lastApprovals = appRes.approvals || [];

  renderBots();
  renderChips();
  renderConnectors();

  const j = (selJob && stRes.jobs.find((x) => x.id === selJob)) || stRes.jobs[0];
  const stName = j ? j.status.toUpperCase() : "IDLE";
  stEl.textContent = `${stName} • NEURAL LINK ACTIVE`;
  liveTextEl.textContent = `${curBot.toUpperCase()} IS ${stName} • SYNCHRONIZED`;
  const dotCls = "dot" + (j && j.status === "running" ? "" : (j && j.status === "took_over" ? " bad" : " ok"));
  liveDotEl.className = dotCls;
  statusDotEl.className = dotCls;
  sessionDotEl.className = dotCls;
  rawLogEl.textContent = (j && j.log) || "Ready.";
  routinesEl.textContent = stRes.routines.length ? stRes.routines.map((x) => `@${x.bot} every ${x.interval_sec}s: ${x.task.slice(0, 45)}`).join("\n") : "None";

  const sig = JSON.stringify([stRes.jobs.map((x) => [x.id, x.status, (x.log || "").length]), lastApprovals.map((a) => a.action_id)]);
  if (sig !== lastSnapshotSig) {
    lastSnapshotSig = sig;
    renderChat();
  }
}

$("runBtn").onclick = go;
$("stopBtn").onclick = async () => { await fetch("/stop", { method: "POST" }); pollAll(); };
$("schedBtn").onclick = sched;
$("schedToggleBtn").onclick = () => $("schedPop").classList.toggle("open");
$("newChatBtn").onclick = () => { selJob = null; taskEl.focus(); showPanel("panelSession"); };
$("saveModelBtn").onclick = saveModel;
$("refreshModelsBtn").onclick = loadModels;
modelSelectEl.onchange = () => { botModelEl.value = ""; saveModel(); };
taskEl.addEventListener("keydown", (e) => { if (e.key === "Enter" && !e.shiftKey) { e.preventDefault(); go(); } });
$("vncBtn").onclick = () => { $("vncFrame").src = "/live/vnc.html?autoconnect=1&resize=scale&path=live/websockify"; $("vncModal").classList.add("open"); };
$("closeVncBtn").onclick = () => { $("vncModal").classList.remove("open"); $("vncFrame").removeAttribute("src"); };

renderArchs();
loadModels();
pollAll();
setInterval(pollAll, 1200);
</script></body></html>"""

class H(BaseHTTPRequestHandler):
    def log_message(self, *a): pass
    def _send(self, code, ct, b):
        self.send_response(code); self.send_header("Content-Type", ct); self.end_headers()
        self.wfile.write(b.encode() if isinstance(b, str) else b)
    def _require_auth(self):
        try:
            return authenticate_headers(self.headers)
        except AuthError as exc:
            self._send(exc.status, "application/json", json.dumps({"error": exc.message}))
            return None
    def do_OPTIONS(self):
        if get_engine().handle(self, "OPTIONS", self.path):
            return
        self.send_response(204); self.end_headers()
    def do_PATCH(self):
        if get_engine().handle(self, "PATCH", self.path):
            return
        self._send(404, "application/json", "{\"error\":\"not found\"}")
    def do_GET(self):
        if get_engine().handle(self, "GET", self.path):
            return
        parsed = urllib.parse.urlsplit(self.path)
        path = parsed.path
        if path in ("/client/mascot.jpg", "/favicon.ico"):
            mf = os.path.join(BASE_DIR, "client", "mascot.jpg")
            if os.path.isfile(mf):
                return self._send(200, "image/jpeg", open(mf, "rb").read())
        if path in ("/", "/client", "/client/index.html"):
            cf = os.path.join(BASE_DIR, "client", "index.html")
            if os.path.isfile(cf):
                return self._send(200, "text/html; charset=utf-8", open(cf, "r", encoding="utf-8").read())
        if path == "/api/models":
            models = {DEF_MODEL, CUA_MODEL}
            with db() as c:
                for row in c.execute("SELECT DISTINCT model FROM bots"):
                    if row["model"]:
                        models.add(row["model"])
            err = ""
            if BASE_URL:
                try:
                    req = urllib.request.Request(f"{BASE_URL.rstrip('/')}/models", headers={"Authorization": f"Bearer {API_KEY}", "User-Agent": "swades/1.0"})
                    with urllib.request.urlopen(req, timeout=3.0) as r:
                        data = json.loads(r.read().decode("utf-8", "replace"))
                    for item in data.get("data") or []:
                        if isinstance(item, dict) and item.get("id"):
                            models.add(item["id"])
                except Exception as exc:
                    err = str(exc)
            return self._send(200, "application/json", json.dumps({"models": sorted(models), "default": DEF_MODEL, "base_url": BASE_URL, "error": err}))
        if path == "/oauth-smoke":
            smoke = os.path.join(BASE_DIR, "tests", "oauth_smoke.html")
            if os.path.isfile(smoke):
                return self._send(200, "text/html; charset=utf-8", open(smoke, "r", encoding="utf-8").read())
            return self._send(404, "text/plain", "oauth_smoke.html not found")
        if path == "/api/connectors":
            owner = self._require_auth()
            if owner is None:
                return
            user = owner if os.environ.get("SWADES_JWT_SECRET") else urllib.parse.parse_qs(parsed.query).get("user", ["default"])[0]
            return self._send(200, "application/json", json.dumps({"connectors": get_connectors().status_list(user=user)}))
        if path == "/api/approvals":
            owner = self._require_auth()
            if owner is None:
                return
            items = HITL.list_pending()
            if os.environ.get("SWADES_JWT_SECRET"):
                items = [a for a in items if a.get("user") == owner]
            return self._send(200, "application/json", json.dumps({"approvals": items}))
        m_cb = re.fullmatch(r"/api/connectors/([^/]+)/auth/callback", path)
        if m_cb:
            cid = m_cb.group(1)
            qs = urllib.parse.parse_qs(parsed.query)
            st = (qs.get("state") or [""])[0]
            code = (qs.get("code") or [""])[0]
            oauth_err = (qs.get("error") or [""])[0]
            mgr = get_connectors()
            info = VAULT.pop_oauth_state(st, cid)
            if oauth_err:
                desc = (qs.get("error_description") or [""])[0]
                return self._send(400, "application/json", json.dumps({"error": oauth_err, "error_description": desc}))
            if not info or not code:
                return self._send(400, "application/json", "{\"error\":\"invalid oauth state or code\"}")
            spec = mgr.specs.get(cid, {})
            oauth = spec.get("oauth") or {}
            params = {
                "grant_type": "authorization_code",
                "code": code,
                "redirect_uri": info["redirect_uri"],
                "client_id": oauth.get("client_id", ""),
                "code_verifier": info["code_verifier"],
            }
            if oauth.get("client_secret"):
                params["client_secret"] = oauth["client_secret"]
            body = urllib.parse.urlencode(params).encode("utf-8")
            req = urllib.request.Request(oauth["token_url"], data=body, headers={"Content-Type": "application/x-www-form-urlencoded", "User-Agent": "swades-connectors/1.0"}, method="POST")
            try:
                with urllib.request.urlopen(req, timeout=15) as r:
                    tok = json.loads(r.read().decode("utf-8", "replace"))
            except urllib.error.HTTPError as exc:
                return self._send(exc.code, "application/json", exc.read().decode("utf-8", "replace") or "{\"error\":\"token exchange failed\"}")
            record = {
                "access_token": tok.get("access_token", ""),
                "refresh_token": tok.get("refresh_token", ""),
                "expires_at": (time.time() + float(tok["expires_in"])) if tok.get("expires_in") else 0.0,
                "auth_type": "oauth2",
                "client_id": oauth.get("client_id", ""),
            }
            VAULT.set_secret(info["user"], cid, record)
            accept = self.headers.get("Accept") or ""
            if "text/html" in accept:
                safe_cid = json.dumps(cid)
                q_cid = urllib.parse.quote(cid, safe="")
                html = (
                    '<!doctype html><html><body style="background:#000;color:#fff;font-family:system-ui;'
                    'display:flex;align-items:center;justify-content:center;height:100vh">'
                    '<p>Connected. Returning to Swades…</p><script>'
                    f"if(window.opener){{try{{window.opener.postMessage({{type:'swades:connector_connected',connector:{safe_cid}}},'*');}}catch(e){{}}window.close();}}"
                    f"location.replace('/?connected={q_cid}');"
                    '</script></body></html>'
                )
                return self._send(200, "text/html; charset=utf-8", html)
            return self._send(200, "application/json", json.dumps({"ok": True, "connector": cid, "user": info["user"]}))
        if path.startswith("/live/"):
            return self._send(404, "text/plain", "noVNC live desktop proxy not active on this port")
        if self.path.startswith("/status") or path == "/ui/status":
            with db() as c:
                data = {
                    "bots": [dict(r) for r in c.execute("SELECT name,model,plugins,length(memory) as mem_bytes,memory FROM bots")],
                    "jobs": [dict(r) for r in c.execute("SELECT id,user,bot,task,status,log,ts FROM jobs ORDER BY id DESC LIMIT 8")],
                    "routines": [dict(r) for r in c.execute("SELECT * FROM routines")],
                }
            return self._send(200, "application/json", json.dumps(data))
        return self._send(200, "text/html; charset=utf-8", HTML)
    def do_DELETE(self):
        if get_engine().handle(self, "DELETE", self.path):
            return
        parsed = urllib.parse.urlsplit(self.path)
        path = parsed.path
        m_dis = re.fullmatch(r"/api/connectors/([^/]+)/disconnect", path)
        if m_dis:
            owner = self._require_auth()
            if owner is None:
                return
            cid = m_dis.group(1)
            user = owner if os.environ.get("SWADES_JWT_SECRET") else urllib.parse.parse_qs(parsed.query).get("user", ["default"])[0]
            mgr = get_connectors()
            sec = VAULT.get_secret(user, cid)
            revoke_url = (mgr.specs.get(cid, {}).get("oauth") or {}).get("revoke_url", "")
            tok = sec.get("refresh_token") or sec.get("access_token") or ""
            if revoke_url and tok:
                try:
                    body = urllib.parse.urlencode({"token": tok}).encode("utf-8")
                    req = urllib.request.Request(revoke_url, data=body, headers={"Content-Type": "application/x-www-form-urlencoded", "User-Agent": "swades-connectors/1.0"}, method="POST")
                    with urllib.request.urlopen(req, timeout=5):
                        pass
                except Exception:
                    pass
            mgr.disconnect(cid)
            VAULT.delete_secret(user, cid)
            return self._send(200, "application/json", json.dumps({"ok": True, "connector": cid}))
        return self._send(404, "application/json", "{\"error\":\"not found\"}")

    def do_POST(self):
        if get_engine().handle(self, "POST", self.path):
            return
        path = urllib.parse.urlsplit(self.path).path
        owner = "default"
        if path.startswith("/api/"):
            owner = self._require_auth()
            if owner is None:
                return
        n = int(self.headers.get("Content-Length") or 0)
        try:
            d = json.loads(self.rfile.read(n) or b"{}")
        except ValueError:
            return self._send(400, "application/json", "{\"error\":\"invalid json\"}")
        m_key = re.fullmatch(r"/api/connectors/([^/]+)/key", path)
        if m_key:
            cid = m_key.group(1)
            mgr = get_connectors()
            user = owner if os.environ.get("SWADES_JWT_SECRET") else d.get("user", "default")
            key_val = str(d.get("api_key") or d.get("token") or "").strip()
            if not key_val:
                return self._send(400, "application/json", "{\"error\":\"api_key required\"}")
            VAULT.set_secret(user, cid, {"api_key": key_val})
            return self._send(200, "application/json", json.dumps({"ok": True, "connector": cid}))
        m_auth = re.fullmatch(r"/api/connectors/([^/]+)/auth/start", path)
        if m_auth:
            cid = m_auth.group(1)
            mgr = get_connectors()
            spec = mgr.specs.get(cid, {})
            oauth = spec.get("oauth") or {}
            if not oauth.get("auth_url"):
                return self._send(400, "application/json", "{\"error\":\"oauth not configured for connector\"}")
            if not oauth.get("client_id"):
                return self._send(400, "application/json", json.dumps({"error": f"OAuth client_id not configured for {cid}. Set its env var in .env (e.g. GOOGLE_OAUTH_CLIENT_ID)."}))
            st = uuid.uuid4().hex
            verifier, challenge = generate_pkce()
            user = owner if os.environ.get("SWADES_JWT_SECRET") else d.get("user", "default")
            redir = d.get("redirect_uri") or f"http://127.0.0.1:{PORT}/api/connectors/{cid}/auth/callback"
            VAULT.save_oauth_state(st, cid, user, verifier, redir)
            qs = urllib.parse.urlencode({
                "client_id": oauth.get("client_id", ""),
                "redirect_uri": redir,
                "response_type": "code",
                "scope": " ".join(oauth.get("scopes") or []),
                "state": st,
                "code_challenge": challenge,
                "code_challenge_method": "S256",
            })
            url = f"{oauth['auth_url']}?{qs}"
            return self._send(200, "application/json", json.dumps({"authorize_url": url, "auth_url": url, "state": st}))
        m_res = re.fullmatch(r"/api/approvals/([^/]+)/resolve", path)
        if m_res:
            aid = m_res.group(1)
            try:
                out = HITL.resolve(aid, d.get("decision", ""), manager=get_connectors(), edited_args=d.get("arguments"))
                return self._send(200, "application/json", json.dumps(out, default=str))
            except (KeyError, ValueError) as exc:
                return self._send(400, "application/json", json.dumps({"error": str(exc)}))
        if self.path.startswith("/stop"):
            with LOCK:
                for jid, p in list(ACTIVE.items()):
                    try:
                        p.send_signal(signal.SIGINT)
                    except (OSError, ValueError):
                        p.terminate()
                    with db() as c:
                        c.execute("UPDATE jobs SET status=?, log=log || ? WHERE id=?", ("took_over", "\nBrowser: you took over\n", jid))
            return self._send(200, "application/json", "{\"status\":\"Browser: you took over\"}")
        if self.path.startswith("/model"):
            if d.get("bot") and d.get("model"):
                with db() as c:
                    c.execute("UPDATE bots SET model=? WHERE name=?", (d["model"], d["bot"]))
            return self._send(200, "application/json", "{\"ok\":true}")
        if self.path.startswith("/routine"):
            with db() as c:
                c.execute("INSERT INTO routines(bot,task,interval_sec,next_run) VALUES(?,?,?,?)",
                          (d.get("bot", "auto"), d.get("task", ""), int(d.get("interval_sec", 300)), time.time() + int(d.get("interval_sec", 300))))
            return self._send(200, "application/json", "{\"ok\":true}")
        jid = enqueue(d.get("bot", "auto"), d.get("task", ""), d.get("user", "default"))
        return self._send(200, "application/json", json.dumps({"job_id": jid}))

def serve():
    validate_startup_security(BIND_HOST)
    validate_cloud_sandbox()
    init_db()
    get_engine()
    RUNNER.recover_on_startup()
    ROUTINE_SCHEDULER.start()
    threading.Thread(target=scheduler, daemon=True).start()
    ThreadingHTTPServer((BIND_HOST, PORT), H).serve_forever()

if __name__ == "__main__":
    serve()
