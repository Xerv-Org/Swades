import json, os, re, sqlite3, subprocess, threading, time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DB_PATH = os.environ.get("SWADES_DAEMON_DB", os.path.expanduser("~/.swades_daemon.db"))
WORK = os.environ.get("SWADES_DAEMON_ROOT", "/tmp/swades_shared_ws")
DEF_MODEL = os.environ.get("AGENT_MODEL", "gpt-oss:20b")
CUA_MODEL = os.environ.get("SWADES_CUA_MODEL", DEF_MODEL)
BASE_URL = os.environ.get("AGENT_BASE_URL", "http://127.0.0.1:11434/v1")
API_KEY = os.environ.get("AGENT_API_KEY", "local")
PORT = int(os.environ.get("SWADES_PORT", "6081"))
os.makedirs(WORK, exist_ok=True)
LOCK = threading.Lock()
ACTIVE = {}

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
            ("coder", DEF_MODEL, "codeact", "Fast coding & testing bot"),
            ("browser", DEF_MODEL, "browser", "Visual Chromium browser bot: ALWAYS use web_open/web_click/web_type/web_scroll (never web_fetch) so pages open visibly on screen."),
            ("cua", CUA_MODEL, "cua", "Desktop/canvas vision CUA bot"),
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
    env.update({
        "WEB_HEADLESS": env.get("WEB_HEADLESS", "0" if has_ui else "1"),
        "AGENT_FAST": env.get("AGENT_FAST", "1"), "AGENT_CRITIC": env.get("AGENT_CRITIC", "0"),
        "AGENT_BASE_URL": BASE_URL, "AGENT_API_KEY": API_KEY,
        "AGENT_MODEL": b["model"], "AGENT_PLUGINS": b["plugins"],
        "AGENT_ROOT": WORK, "AGENT_HOME": f"/tmp/swades_bot_{bot_name}",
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

HTML = r"""<!doctype html><html><head><meta charset="utf-8"><title>Swades OS — Bot Roster & Live Desktop</title>
<style>
*{box-sizing:border-box;margin:0;padding:0}
html,body{width:100%;height:100%;overflow:hidden;background:#000000;font-family:system-ui,sans-serif;color:#FFFFFF}
#app{display:grid;grid-template-columns:250px 1fr 380px;width:100%;height:100%}
.side{background:#000000;border-right:1px solid #262626;padding:12px;display:flex;flex-direction:column;gap:10px;overflow:auto}
.right{background:#000000;border-left:1px solid #262626;padding:12px;display:flex;flex-direction:column;gap:8px;overflow:hidden}
.mid{position:relative;background:#000000}
iframe{width:100%;height:100%;border:0;display:block}
h2{font-size:13px;text-transform:uppercase;letter-spacing:.05em;color:#DD8343;margin-top:4px}
.bot{padding:8px 10px;border:1px solid #262626;border-radius:8px;cursor:pointer;background:#0a0a0a;font-size:12px;color:#FFFFFF}
.bot.active{border-color:#DD8343;background:#141414}
.bot small{display:block;color:#a3a3a3;font-size:11px;margin-top:2px}
input,textarea,button{font:inherit;font-size:12px;border-radius:6px;border:1px solid #262626;background:#000000;color:#FFFFFF;padding:7px}
textarea{height:76px;resize:vertical}
button{background:#DD8343;border-color:#DD8343;color:#000000;cursor:pointer;font-weight:700}
button.stop{background:#dc2626;border-color:#dc2626;color:#FFFFFF}
button.teal{background:#000000;border-color:#DD8343;color:#DD8343}
.row{display:flex;gap:6px}
.pill{font-size:11px;padding:2px 7px;border-radius:999px;background:#141414;border:1px solid #DD8343;color:#DD8343}
#log{flex:1;overflow:auto;background:#000000;border:1px solid #262626;border-radius:6px;padding:8px;font:11px/1.4 monospace;white-space:pre-wrap;color:#FFFFFF}
.card{background:#000000;border:1px solid #262626;border-radius:6px;padding:7px;font-size:11px;color:#FFFFFF;max-height:110px;overflow:auto;white-space:pre-wrap}
</style></head><body>
<div id="app">
  <div class="side">
    <div style="display:flex;justify-content:space-between;align-items:center"><b>Swades OS</b><span id="st" class="pill">IDLE</span></div>
    <h2>User Thread</h2>
    <input id="user" value="soham" placeholder="User name">
    <h2>Bot Roster</h2>
    <div id="bots"></div>
    <h2>Routines</h2>
    <div id="routines" class="card">None</div>
    <h2>Recent Jobs</h2>
    <div id="jobs" class="card">None</div>
  </div>
  <div class="mid">
    <iframe src="/live/vnc.html?autoconnect=1&resize=scale&path=live/websockify"></iframe>
  </div>
  <div class="right">
    <div style="display:flex;justify-content:space-between;align-items:center"><b>Bot Control &amp; Output</b><span id="activeBot" style="color:#60a5fa;font-size:12px">auto</span></div>
    <textarea id="task" placeholder="Give any instruction... (@auto routes automatically; or use @coder, @browser, @cua, @spawn)"></textarea>
    <div class="row"><button style="flex:1" onclick="go()">Run Bot</button><button class="stop" onclick="fetch('/ui/stop',{method:'POST'})">Stop</button></div>
    <div class="row"><input id="sec" type="number" value="300" style="width:78px"><button class="teal" style="flex:1" onclick="sched()">Schedule Routine (sec)</button></div>
    <h2>Selected Bot Model &amp; Memory</h2>
    <div class="row"><input id="botModel" style="flex:1" placeholder="Model name"><button onclick="saveModel()">Set Model</button></div>
    <div id="mem" class="card">(empty)</div>
    <h2>Output &amp; Live Execution</h2>
    <div id="log">Ready.</div>
  </div>
</div>
<script>
let curBot="auto",selJob=null,lastBot="";
function pick(b){curBot=b;activeBot.textContent=b;renderBots();}
function pickJob(id){selJob=id;}
let lastData={bots:[],jobs:[],routines:[]};
function renderBots(){
  bots.innerHTML=lastData.bots.map(b=>`<div class="bot ${b.name===curBot?"active":""}" onclick="pick('${b.name}')"><b>@${b.name}</b><small>${b.model} &bull; ${b.plugins} &bull; mem ${b.mem_bytes}B</small></div>`).join("");
  const cur=lastData.bots.find(b=>b.name===curBot);
  if(cur&&curBot!==lastBot){botModel.value=cur.model;lastBot=curBot;}
  mem.textContent=(cur&&cur.memory)||"(empty)";
}
async function saveModel(){await fetch("/ui/model",{method:"POST",headers:{"Content-Type":"application/json"},body:JSON.stringify({bot:curBot,model:botModel.value.trim()})});}
async function go(){selJob=null;await fetch("/ui/run",{method:"POST",headers:{"Content-Type":"application/json"},body:JSON.stringify({user:user.value||"default",bot:curBot,task:task.value})});}
async function sched(){await fetch("/ui/routine",{method:"POST",headers:{"Content-Type":"application/json"},body:JSON.stringify({bot:curBot,task:task.value,interval_sec:+sec.value})});}
function esc(s){return s.replace(/[&<>]/g,c=>({"&":"&amp;","<":"&lt;",">":"&gt;"}[c]));}
function fmtLog(raw){
  const lines=raw.split("\n"),trace=[],ans=[];
  let inTrace=true;
  for(const l of lines){
    if(inTrace&&(/^(checkpoint |mode=|=== cycle |\[[0-9]+\] |  |ledger |tokens=|\s*$)/.test(l)))trace.push(l);
    else{inTrace=false;ans.push(l);}
  }
  const tHtml=trace.length?`<details ${ans.length?"":"open"}><summary style="cursor:pointer;color:#94a3b8;margin-bottom:6px">Trace (${trace.length} lines)</summary><pre style="color:#94a3b8;font-size:11px;white-space:pre-wrap">${esc(trace.join("\n"))}</pre></details>`:"";
  const aHtml=ans.length?`<div style="margin-top:6px;color:#f8fafc;font:13px/1.5 system-ui,sans-serif;white-space:pre-wrap">${esc(ans.join("\n").trim())}</div>`:"";
  return tHtml+aHtml||"Ready.";
}
let prevRaw="";
setInterval(async()=>{
  const r=await fetch("/ui/status").then(x=>x.json());lastData=r;renderBots();
  const j=(selJob&&r.jobs.find(x=>x.id===selJob))||r.jobs[0];st.textContent=j?j.status.toUpperCase():"IDLE";
  st.style.color=(j&&j.status==="running")?"#f59e0b":"#22c55e";
  if(j&&prevRaw!==j.log){prevRaw=j.log;log.innerHTML=fmtLog(j.log);log.scrollTop=log.scrollHeight;}
  routines.textContent=r.routines.length?r.routines.map(x=>`@${x.bot} every ${x.interval_sec}s: ${x.task.slice(0,45)}`).join("\n"):"None";
  jobs.innerHTML=r.jobs.map(x=>`<div style="cursor:pointer;${j&&j.id===x.id?"color:#60a5fa":""}" onclick="pickJob(${x.id})">#${x.id} [${x.user}] @${x.bot} -> ${x.status}</div>`).join("")||"None";
},1000);
</script></body></html>"""

class H(BaseHTTPRequestHandler):
    def log_message(self, *a): pass
    def _send(self, code, ct, b):
        self.send_response(code); self.send_header("Content-Type", ct); self.end_headers()
        self.wfile.write(b.encode() if isinstance(b, str) else b)
    def do_GET(self):
        if self.path.startswith("/status"):
            with db() as c:
                data = {
                    "bots": [dict(r) for r in c.execute("SELECT name,model,plugins,length(memory) as mem_bytes,memory FROM bots")],
                    "jobs": [dict(r) for r in c.execute("SELECT id,user,bot,task,status,log,ts FROM jobs ORDER BY id DESC LIMIT 8")],
                    "routines": [dict(r) for r in c.execute("SELECT * FROM routines")],
                }
            return self._send(200, "application/json", json.dumps(data))
        return self._send(200, "text/html; charset=utf-8", HTML)
    def do_POST(self):
        n = int(self.headers.get("Content-Length", 0))
        d = json.loads(self.rfile.read(n) or b"{}")
        if self.path.startswith("/stop"):
            with LOCK:
                for p in list(ACTIVE.values()):
                    p.terminate()
            return self._send(200, "application/json", "{}")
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
    init_db()
    threading.Thread(target=scheduler, daemon=True).start()
    ThreadingHTTPServer(("127.0.0.1", PORT), H).serve_forever()

if __name__ == "__main__":
    serve()
