import os, shutil, hashlib, threading, time
from datetime import datetime
from concurrent.futures import ThreadPoolExecutor
from flask import Flask, render_template_string, jsonify, request, session

app = Flask(__name__)
app.secret_key = "declutter_secret_2024"

# ─── Config ────────────────────────────────────────────────
DEFAULT_WATCH = os.path.expanduser("~/Downloads")
DEST          = os.path.expanduser("~/Organized")
RECYCLE       = os.path.expanduser("~/RecycleBin")
AUTO          = False

TYPES = {
    "Images":    {".jpg",".jpeg",".png",".gif",".webp",".bmp",".svg",".tiff",".heic"},
    "Videos":    {".mp4",".mkv",".avi",".mov",".wmv",".flv",".m4v",".webm"},
    "Documents": {".pdf",".docx",".txt",".xlsx",".pptx",".csv",".doc",".odt",".rtf"},
    "Music":     {".mp3",".wav",".flac",".aac",".ogg",".m4a",".wma"},
    "Archives":  {".zip",".rar",".7z",".tar",".gz",".bz2",".xz"},
}
# O(1) ext lookup — flat reverse map
EXT_MAP = {ext: c for c, exts in TYPES.items() for ext in exts}

IGNORE_EXT   = {".tmp",".ini",".ds_store",".part",".crdownload"}
IGNORE_NAMES = {"desktop.ini","thumbs.db",".ds_store"}

# ─── State ─────────────────────────────────────────────────
USERS      = {}
WATCH_PATH = {"path": DEFAULT_WATCH}
REAL_LOGS  = []
MAX_LOGS   = 300

# ── SPEED FIX 1: MD5 cache keyed on (mtime, size) ──────────
_hash_cache: dict = {}
_cache_lock = threading.Lock()

# ── SPEED FIX 2: Persistent DEST index (skip re-scan) ──────
_dest_index: dict  = {}   # (size, hash) → path
_dest_mtime: float = 0.0
_dest_lock  = threading.Lock()

def add_log(msg, t="info"):
    REAL_LOGS.insert(0, {"time": datetime.now().strftime("%H:%M:%S"), "msg": msg, "type": t})
    if len(REAL_LOGS) > MAX_LOGS:
        REAL_LOGS.pop()

# ─── Fast hash with cache ───────────────────────────────────
def fhash(path: str) -> str:
    try:
        st  = os.stat(path)
        key = (st.st_mtime, st.st_size)
        with _cache_lock:
            if path in _hash_cache and _hash_cache[path][0] == key:
                return _hash_cache[path][1]
        h = hashlib.md5()
        # SPEED FIX 3: 1 MB read chunks (was 8 KB)
        with open(path, "rb") as f:
            while chunk := f.read(1 << 20):
                h.update(chunk)
        digest = h.hexdigest()
        with _cache_lock:
            _hash_cache[path] = (key, digest)
        return digest
    except OSError:
        return ""

def cat(filename: str) -> str:
    return EXT_MAP.get(os.path.splitext(filename)[1].lower(), "Others")

def skip(name: str) -> bool:
    n = name.lower()
    return n in IGNORE_NAMES or os.path.splitext(n)[1] in IGNORE_EXT

def to_recycle(path: str):
    os.makedirs(RECYCLE, exist_ok=True)
    name = os.path.basename(path)
    dest = os.path.join(RECYCLE, name)
    base, ext = os.path.splitext(dest)
    i = 1
    while os.path.exists(dest):
        dest = f"{base}_{i}{ext}"; i += 1
    shutil.move(path, dest)
    add_log(f"♻️  Recycled: {name}", "warn")

# ── SPEED FIX 4: Incremental DEST index (only rebuild on change) ─
def get_dest_index() -> dict:
    global _dest_mtime
    if not os.path.isdir(DEST):
        return {}
    try:
        cur_mtime = max(
            os.path.getmtime(root)
            for root, _, _ in os.walk(DEST)
        )
    except Exception:
        cur_mtime = 0.0
    with _dest_lock:
        if cur_mtime <= _dest_mtime and _dest_index:
            return dict(_dest_index)          # still fresh, skip re-scan
    all_files = [
        os.path.join(root, f)
        for root, _, files in os.walk(DEST)
        for f in files if not skip(f)
    ]
    def _h(p):
        try:
            return (os.path.getsize(p), fhash(p)), p
        except Exception:
            return None, None
    # SPEED FIX 5: parallel hash of dest files
    idx: dict = {}
    with ThreadPoolExecutor(max_workers=8) as ex:
        for key, path in ex.map(_h, all_files):
            if key and key[1]:
                idx[key] = path
    with _dest_lock:
        _dest_index.clear()
        _dest_index.update(idx)
        _dest_mtime = cur_mtime
    return dict(idx)

# ─── Organize ───────────────────────────────────────────────
def organize():
    watch = WATCH_PATH["path"]
    os.makedirs(DEST, exist_ok=True)
    add_log("🔍 Building destination index…", "info")
    done  = get_dest_index()
    seen  = {}
    moved = deleted = errors = 0

    files = [f for f in os.listdir(watch)
             if os.path.isfile(os.path.join(watch, f)) and not skip(f)]
    add_log(f"📂 {len(files)} files found in watch folder", "info")

    # SPEED FIX 6: parallel hash of watch files
    def _hash_src(f):
        p = os.path.join(watch, f)
        try:
            return f, p, os.path.getsize(p), fhash(p)
        except Exception:
            return f, p, 0, ""

    with ThreadPoolExecutor(max_workers=8) as ex:
        results = list(ex.map(_hash_src, files))

    for fname, src, sz, digest in results:
        if not digest:
            errors += 1; continue
        key = (sz, digest)
        if key in seen:
            to_recycle(src); deleted += 1; continue
        seen[key] = src
        if key in done:
            to_recycle(src); deleted += 1; continue
        category  = cat(fname)
        dest_path = os.path.join(DEST, category, fname)
        os.makedirs(os.path.dirname(dest_path), exist_ok=True)
        base, ext = os.path.splitext(dest_path)
        i = 1
        while os.path.exists(dest_path):
            dest_path = f"{base}_{i}{ext}"; i += 1
        try:
            shutil.move(src, dest_path)
            done[key] = dest_path
            with _dest_lock:
                _dest_index[key] = dest_path
            moved += 1
            add_log(f"📁 {fname} → {category}", "success")
        except Exception as e:
            errors += 1; add_log(f"❌ {fname}: {e}", "error")

    add_log(f"✅ Done — moved {moved}, recycled {deleted}, errors {errors}", "success")
    return moved

def duplicates():
    watch = WATCH_PATH["path"]
    done  = get_dest_index()
    seen  = {}; n = 0
    all_files = [
        os.path.join(root, f)
        for root, _, files in os.walk(watch)
        for f in sorted(files) if not skip(f)
    ]
    def _h(p):
        try: return p, os.path.getsize(p), fhash(p)
        except: return p, 0, ""
    with ThreadPoolExecutor(max_workers=8) as ex:
        for p, sz, digest in ex.map(_h, all_files):
            if not digest: continue
            k = (sz, digest)
            if k in done or k in seen:
                to_recycle(p); n += 1
            else:
                seen[k] = p
    add_log(f"🔍 Duplicates — recycled {n}", "info")
    return n

def junk():
    watch = WATCH_PATH["path"]; n = 0
    for root, _, files in os.walk(watch):
        for f in files:
            if os.path.splitext(f)[1].lower() in {".tmp",".log",".cache",".bak"}:
                try: to_recycle(os.path.join(root, f)); n += 1
                except: pass
    add_log(f"🗑️  Junk cleaned — {n} recycled", "info")
    return n

def insights():
    watch = WATCH_PATH["path"]
    size = count = 0
    tc = {k: 0 for k in TYPES}; tc["Others"] = 0
    for root, _, files in os.walk(watch):
        for f in files:
            p = os.path.join(root, f)
            try: size += os.path.getsize(p); count += 1; tc[cat(f)] += 1
            except: pass
    return {"files": count, "size_mb": round(size/1048576, 2), "types": tc, "path": watch}

def auto_loop():
    while True:
        if AUTO: organize()
        time.sleep(5)

threading.Thread(target=auto_loop, daemon=True).start()

# ─── Auth ──────────────────────────────────────────────────
def hash_pw(pw): return hashlib.sha256(pw.encode()).hexdigest()
def logged_in(): return bool(session.get("user"))

@app.route("/api/signup", methods=["POST"])
def signup():
    d = request.json or {}
    u, p = d.get("username","").strip(), d.get("password","")
    if not u or not p:  return jsonify({"error":"Fill all fields"})
    if u in USERS:      return jsonify({"error":"Username taken"})
    if len(p) < 4:      return jsonify({"error":"Password min 4 chars"})
    USERS[u] = hash_pw(p); session["user"] = u
    add_log(f"👤 Registered: {u}", "success")
    return jsonify({"ok":True,"user":u})

@app.route("/api/login", methods=["POST"])
def login():
    d = request.json or {}
    u, p = d.get("username","").strip(), d.get("password","")
    if USERS.get(u) == hash_pw(p):
        session["user"] = u; add_log(f"🔐 Login: {u}", "info")
        return jsonify({"ok":True,"user":u})
    return jsonify({"error":"Invalid credentials"})

@app.route("/api/logout")
def logout():
    u = session.pop("user", None)
    if u: add_log(f"👋 Logout: {u}", "info")
    return jsonify({"ok":True})

@app.route("/api/me")
def me(): return jsonify({"user": session.get("user")})

# ─── App routes ────────────────────────────────────────────
@app.route("/action/<name>")
def action(name):
    if not logged_in(): return jsonify({"error":"Unauthorized"}), 401
    fn = {"organize":organize,"duplicates":duplicates,"junk":junk}.get(name)
    return jsonify({"result":fn()} if fn else {"error":"unknown"})

@app.route("/insights")
def get_insights():
    if not logged_in(): return jsonify({"error":"Unauthorized"}), 401
    return jsonify(insights())

@app.route("/toggle_auto")
def toggle_auto():
    if not logged_in(): return jsonify({"error":"Unauthorized"}), 401
    global AUTO; AUTO = not AUTO
    add_log(f"⏱️  Auto {'on' if AUTO else 'off'}", "info")
    return jsonify({"auto":AUTO})

@app.route("/api/set_watch", methods=["POST"])
def set_watch():
    if not logged_in(): return jsonify({"error":"Unauthorized"}), 401
    p = (request.json or {}).get("path","").strip()
    if not p or not os.path.isdir(p): return jsonify({"error":"Invalid path"})
    WATCH_PATH["path"] = p
    add_log(f"📂 Watch → {p}", "info")
    return jsonify({"ok":True})

@app.route("/api/logs")
def get_logs():
    if not logged_in(): return jsonify({"error":"Unauthorized"}), 401
    return jsonify(REAL_LOGS[:100])

@app.route("/api/recycle_list")
def recycle_list():
    if not logged_in(): return jsonify({"error":"Unauthorized"}), 401
    if not os.path.isdir(RECYCLE): return jsonify({"files":[],"sizes":[]})
    files = sorted(os.listdir(RECYCLE), reverse=True)[:60]
    sizes = []
    for f in files:
        try:   sizes.append(round(os.path.getsize(os.path.join(RECYCLE,f))/1024,1))
        except: sizes.append(0)
    return jsonify({"files":files,"sizes":sizes})

@app.route("/api/empty_recycle")
def empty_recycle():
    if not logged_in(): return jsonify({"error":"Unauthorized"}), 401
    n = 0
    if os.path.isdir(RECYCLE):
        for f in os.listdir(RECYCLE):
            try: os.remove(os.path.join(RECYCLE,f)); n += 1
            except: pass
    add_log(f"🗑️ Recycle emptied — {n} files permanently deleted", "warn")
    return jsonify({"deleted":n})

@app.route("/")
def home(): return render_template_string(HTML)

# ─── HTML ──────────────────────────────────────────────────
HTML = r"""<!DOCTYPE html>
<html lang="en" data-theme="dark">
<head>
<meta charset="UTF-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>Digital Declutter</title>
<link href="https://fonts.googleapis.com/css2?family=Outfit:wght@300;400;500;600;700;800&family=JetBrains+Mono:wght@400;500&display=swap" rel="stylesheet">
<style>
:root[data-theme="dark"]{
  --bg:#07090f;--bg2:#0d1117;--bg3:#161b26;--bg4:#1c2333;
  --border:#21293d;--border2:#2d3a52;
  --text:#e6edf3;--sub:#7d8998;--sub2:#4a5568;
  --accent:#2f81f7;--accent-glow:rgba(47,129,247,.22);
  --green:#3fb950;--green-bg:rgba(63,185,80,.12);
  --red:#f85149;--red-bg:rgba(248,81,73,.12);
  --orange:#d29922;--orange-bg:rgba(210,153,34,.12);
  --purple:#bc8cff;--purple-bg:rgba(188,140,255,.12);
  --cyan:#79c0ff;--card:#0d1117;
  --shadow:0 8px 40px rgba(0,0,0,.65);
  --header-bg:rgba(7,9,15,.88);
}
:root[data-theme="light"]{
  --bg:#f3f6fb;--bg2:#ffffff;--bg3:#eef1f7;--bg4:#e4e9f2;
  --border:#d0d7de;--border2:#b0bac6;
  --text:#1f2328;--sub:#6e7781;--sub2:#9ba3ac;
  --accent:#0969da;--accent-glow:rgba(9,105,218,.15);
  --green:#1a7f37;--green-bg:rgba(26,127,55,.1);
  --red:#cf222e;--red-bg:rgba(207,34,46,.1);
  --orange:#9a6700;--orange-bg:rgba(154,103,0,.1);
  --purple:#8250df;--purple-bg:rgba(130,80,223,.1);
  --cyan:#0550ae;--card:#ffffff;
  --shadow:0 4px 20px rgba(0,0,0,.09);
  --header-bg:rgba(243,246,251,.92);
}
*{box-sizing:border-box;margin:0;padding:0}
body{font-family:'Outfit',sans-serif;background:var(--bg);color:var(--text);min-height:100vh;transition:background .25s,color .25s}
::-webkit-scrollbar{width:5px;height:5px}
::-webkit-scrollbar-track{background:transparent}
::-webkit-scrollbar-thumb{background:var(--border2);border-radius:8px}

/* ── AUTH ── */
#auth-overlay{
  position:fixed;inset:0;background:var(--bg);display:flex;align-items:center;justify-content:center;z-index:999;
  background-image:radial-gradient(ellipse 70% 45% at 50% -10%,rgba(47,129,247,.18),transparent);
}
.auth-wrap{width:400px;max-width:94vw}
.auth-logo{text-align:center;margin-bottom:28px}
.auth-logo .aicon{font-size:44px;display:block;margin-bottom:10px;filter:drop-shadow(0 0 22px rgba(47,129,247,.55))}
.auth-logo h1{font-size:27px;font-weight:800;letter-spacing:-.04em;background:linear-gradient(135deg,var(--text) 35%,var(--accent));-webkit-background-clip:text;-webkit-text-fill-color:transparent;background-clip:text}
.auth-logo p{font-size:13px;color:var(--sub);margin-top:5px}
.auth-box{background:var(--bg2);border:1px solid var(--border);border-radius:16px;padding:28px 30px;box-shadow:var(--shadow)}
.auth-tabs{display:flex;background:var(--bg3);border-radius:10px;padding:4px;margin-bottom:22px;gap:4px}
.auth-tab{flex:1;padding:8px;font-size:13px;font-weight:700;border-radius:7px;cursor:pointer;border:none;background:transparent;color:var(--sub);font-family:inherit;transition:all .2s}
.auth-tab.active{background:var(--accent);color:#fff;box-shadow:0 2px 10px var(--accent-glow)}
.field{margin-bottom:14px}
.field label{font-size:11px;font-weight:700;color:var(--sub);display:block;margin-bottom:6px;text-transform:uppercase;letter-spacing:.08em}
.field input{width:100%;background:var(--bg3);border:1.5px solid var(--border);border-radius:9px;padding:10px 14px;font-size:14px;font-family:inherit;color:var(--text);outline:none;transition:border-color .2s,box-shadow .2s}
.field input:focus{border-color:var(--accent);box-shadow:0 0 0 3px var(--accent-glow)}
.auth-btn{width:100%;padding:11px;background:var(--accent);color:#fff;border:none;border-radius:9px;font-size:14px;font-weight:700;cursor:pointer;font-family:inherit;margin-top:6px;transition:opacity .2s,transform .1s;letter-spacing:.02em}
.auth-btn:hover{opacity:.88} .auth-btn:active{transform:scale(.99)}
.auth-err{font-size:12px;color:var(--red);margin-top:10px;min-height:18px;text-align:center}

/* ── HEADER ── */
header{
  position:sticky;top:0;z-index:50;
  background:var(--header-bg);backdrop-filter:blur(18px);-webkit-backdrop-filter:blur(18px);
  border-bottom:1px solid var(--border);
  padding:0 28px;height:56px;display:flex;align-items:center;justify-content:space-between;
  transition:background .25s;
}
.logo{display:flex;align-items:center;gap:10px;font-size:17px;font-weight:800;letter-spacing:-.03em}
.logo-icon{width:32px;height:32px;background:linear-gradient(135deg,var(--accent),var(--purple));border-radius:9px;display:flex;align-items:center;justify-content:center;font-size:17px;flex-shrink:0;box-shadow:0 2px 10px var(--accent-glow)}
.header-right{display:flex;align-items:center;gap:8px}
.pill{font-size:10px;padding:3px 10px;border-radius:20px;font-weight:700;letter-spacing:.06em;text-transform:uppercase}
.pill.off{background:var(--bg4);color:var(--sub)}
.pill.on{background:var(--green-bg);color:var(--green);border:1px solid rgba(63,185,80,.3)}
.hbtn{height:32px;padding:0 13px;background:var(--bg3);border:1px solid var(--border);border-radius:8px;cursor:pointer;font-size:12px;font-weight:600;color:var(--text);font-family:inherit;display:flex;align-items:center;gap:6px;transition:border-color .2s,background .2s}
.hbtn:hover{border-color:var(--border2);background:var(--bg4)}
.user-chip{font-size:12px;color:var(--sub);background:var(--bg3);padding:5px 12px;border-radius:20px;border:1px solid var(--border);display:flex;align-items:center;gap:6px}

/* ── PAGE ── */
#app{display:none}
.page{max-width:1120px;margin:0 auto;padding:24px 24px 60px}

/* ── WATCH BAR ── */
.watch-bar{
  background:var(--bg2);border:1px solid var(--border);border-radius:14px;
  padding:16px 20px;margin-bottom:18px;
}
.watch-top{display:flex;align-items:center;gap:10px;flex-wrap:wrap}
.watch-label{font-size:12px;font-weight:700;color:var(--sub);text-transform:uppercase;letter-spacing:.07em;white-space:nowrap;display:flex;align-items:center;gap:6px}
#watch-input{
  flex:1;min-width:200px;background:var(--bg3);border:1.5px solid var(--border);
  border-radius:9px;padding:9px 13px;font-size:13px;font-family:'JetBrains Mono',monospace;
  color:var(--text);outline:none;transition:border-color .2s
}
#watch-input:focus{border-color:var(--accent);box-shadow:0 0 0 3px var(--accent-glow)}
.set-btn{padding:9px 20px;background:var(--accent);color:#fff;border:none;border-radius:9px;font-size:13px;font-weight:700;cursor:pointer;font-family:inherit;transition:opacity .2s;white-space:nowrap}
.set-btn:hover{opacity:.88}
.watch-stats{display:flex;gap:12px;flex-wrap:wrap;margin-top:14px;padding-top:13px;border-top:1px solid var(--border)}
.wstat{display:flex;align-items:center;gap:7px;font-size:12px;color:var(--sub);background:var(--bg3);padding:5px 11px;border-radius:20px;border:1px solid var(--border)}
.wstat .wi{font-size:15px}
.wstat strong{color:var(--text);font-weight:700}

/* ── METRICS ── */
.metrics{display:grid;grid-template-columns:repeat(auto-fill,minmax(155px,1fr));gap:10px;margin-bottom:18px}
.metric{background:var(--bg2);border:1px solid var(--border);border-radius:13px;padding:16px 18px;position:relative;overflow:hidden;transition:border-color .2s}
.metric:hover{border-color:var(--border2)}
.metric::after{content:'';position:absolute;top:0;left:0;right:0;height:3px;background:var(--m-color,var(--accent));opacity:.8}
.metric .lbl{font-size:10px;font-weight:700;color:var(--sub);text-transform:uppercase;letter-spacing:.08em;margin-bottom:7px}
.metric .val{font-size:30px;font-weight:800;letter-spacing:-.05em;color:var(--m-color,var(--text))}
.metric .delta{font-size:11px;color:var(--sub2);margin-top:4px}

/* ── SECTION TITLE ── */
.sec{font-size:11px;font-weight:700;color:var(--sub);text-transform:uppercase;letter-spacing:.1em;margin:20px 0 12px;display:flex;align-items:center;gap:8px}

/* ── CARDS ── */
.cards{display:grid;grid-template-columns:repeat(auto-fill,minmax(240px,1fr));gap:13px;margin-bottom:20px}
.card{background:var(--card);border:1px solid var(--border);border-radius:15px;padding:22px;transition:border-color .2s,box-shadow .2s;position:relative;overflow:hidden}
.card:hover{border-color:var(--border2);box-shadow:0 6px 28px rgba(0,0,0,.18)}
.card-icon{font-size:26px;margin-bottom:13px;display:block;line-height:1}
.card h3{font-size:15px;font-weight:700;margin-bottom:5px;letter-spacing:-.02em}
.card p{font-size:12px;color:var(--sub);line-height:1.7;margin-bottom:18px}
.action-btn{
  width:100%;padding:10px 14px;font-size:13px;font-weight:700;border-radius:9px;
  border:1.5px solid var(--border2);background:transparent;color:var(--text);
  cursor:pointer;font-family:inherit;transition:all .18s;
  display:flex;align-items:center;justify-content:center;gap:7px;
}
.action-btn:hover{background:var(--bg3);border-color:var(--accent);color:var(--accent);box-shadow:0 0 0 3px var(--accent-glow)}
.action-btn:disabled{color:var(--sub2);pointer-events:none;border-color:var(--border)}
.action-btn.running{border-color:var(--orange);color:var(--orange);background:var(--orange-bg)}
.action-btn.done{background:var(--green-bg);border-color:var(--green);color:var(--green)}
.action-btn.auto-on{background:var(--green-bg);border-color:var(--green);color:var(--green)}
.pbar{height:3px;background:var(--border);border-radius:3px;margin-top:13px;overflow:hidden;display:none}
.pbar.show{display:block}
.pfill{height:100%;background:linear-gradient(90deg,var(--accent),var(--purple));border-radius:3px;animation:indeterminate 1.4s infinite ease-in-out}
@keyframes indeterminate{0%{width:0%;margin-left:0}50%{width:55%;margin-left:22%}100%{width:0%;margin-left:100%}}

/* ── DIVIDER ── */
.divider{height:1px;background:var(--border);margin:22px 0}

/* ── BOTTOM ── */
.bottom{display:grid;grid-template-columns:1fr 1fr;gap:13px}
@media(max-width:680px){.bottom{grid-template-columns:1fr}}
.panel{background:var(--bg2);border:1px solid var(--border);border-radius:15px;padding:18px;display:flex;flex-direction:column}
.panel-hdr{display:flex;align-items:center;justify-content:space-between;margin-bottom:14px;flex-shrink:0}
.panel-hdr h3{font-size:11px;font-weight:700;color:var(--sub);text-transform:uppercase;letter-spacing:.1em;display:flex;align-items:center;gap:7px}
.live-dot{width:7px;height:7px;border-radius:50%;background:var(--green);box-shadow:0 0 7px var(--green);animation:blink 2s infinite}
@keyframes blink{0%,100%{opacity:1}50%{opacity:.35}}
.panel-action{font-size:11px;color:var(--sub);background:none;border:1px solid var(--border);border-radius:6px;cursor:pointer;padding:3px 10px;font-family:inherit;font-weight:600;transition:all .2s}
.panel-action:hover{border-color:var(--red);color:var(--red)}

/* ── LOG ── */
#log-list{list-style:none;overflow-y:auto;max-height:300px;padding-right:4px}
#log-list li{font-size:11.5px;padding:6px 0;border-bottom:1px solid var(--bg3);display:flex;align-items:flex-start;gap:8px;animation:fadeIn .25s ease}
#log-list li:last-child{border-bottom:none}
@keyframes fadeIn{from{opacity:0;transform:translateY(-3px)}to{opacity:1;transform:none}}
.lt{color:var(--sub2);white-space:nowrap;font-size:10px;font-family:'JetBrains Mono',monospace;padding-top:1px;flex-shrink:0}
.lm{flex:1;line-height:1.5;font-family:'JetBrains Mono',monospace;word-break:break-all}
.lt-success{color:var(--green)} .lt-error{color:var(--red)} .lt-warn{color:var(--orange)} .lt-info{color:var(--text)}

/* ── RECYCLE ── */
#recycle-list{list-style:none;overflow-y:auto;max-height:300px;padding-right:4px}
#recycle-list li{font-size:12px;padding:6px 0;border-bottom:1px solid var(--bg3);color:var(--sub);display:flex;align-items:center;justify-content:space-between;gap:8px;font-family:'JetBrains Mono',monospace}
#recycle-list li:last-child{border-bottom:none}
.rname{flex:1;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.rsize{font-size:10px;color:var(--sub2);flex-shrink:0}
.empty-msg{text-align:center;padding:30px 0;display:flex;flex-direction:column;align-items:center;gap:8px;color:var(--sub2)}
.empty-msg span:first-child{font-size:30px;opacity:.35}
.empty-msg span:last-child{font-size:12px}

/* ── TOAST ── */
#toast{position:fixed;bottom:24px;right:24px;z-index:300;display:flex;flex-direction:column;gap:8px;pointer-events:none}
.ti{background:var(--bg2);border:1px solid var(--border);border-radius:11px;padding:12px 16px;font-size:13px;box-shadow:var(--shadow);display:flex;align-items:center;gap:10px;animation:tIn .3s ease;max-width:300px;font-weight:500}
@keyframes tIn{from{opacity:0;transform:translateX(16px)}to{opacity:1;transform:none}}
.ti.fade{animation:tOut .3s ease forwards}
@keyframes tOut{to{opacity:0;transform:translateX(16px)}}
</style>
</head>
<body>

<div id="toast"></div>

<!-- AUTH -->
<div id="auth-overlay">
  <div class="auth-wrap">
    <div class="auth-logo">
      <span class="aicon">🧹</span>
      <h1>Digital Declutter</h1>
      <p>Fast, smart file organization — now with parallel processing</p>
    </div>
    <div class="auth-box">
      <div class="auth-tabs">
        <button class="auth-tab active" onclick="showTab('login')">Sign In</button>
        <button class="auth-tab" onclick="showTab('signup')">Create Account</button>
      </div>
      <div id="tab-login">
        <div class="field"><label>Username</label><input id="l-user" type="text" placeholder="your username" autocomplete="username"></div>
        <div class="field"><label>Password</label><input id="l-pass" type="password" placeholder="••••••••" onkeydown="if(event.key==='Enter')doLogin()"></div>
        <button class="auth-btn" onclick="doLogin()">Sign In →</button>
      </div>
      <div id="tab-signup" style="display:none">
        <div class="field"><label>Username</label><input id="s-user" type="text" placeholder="choose a username"></div>
        <div class="field"><label>Password</label><input id="s-pass" type="password" placeholder="min 4 characters" onkeydown="if(event.key==='Enter')doSignup()"></div>
        <button class="auth-btn" onclick="doSignup()">Create Account →</button>
      </div>
      <div class="auth-err" id="auth-err"></div>
    </div>
  </div>
</div>

<!-- APP -->
<div id="app">
  <header>
    <div class="logo">
      <div class="logo-icon">🧹</div>
      Digital Declutter
    </div>
    <div class="header-right">
      <span id="badge" class="pill off">Auto off</span>
      <div class="user-chip">👤 <span id="uname"></span></div>
      <button class="hbtn" onclick="toggleTheme()" id="theme-btn">🌙 Dark</button>
      <button class="hbtn" onclick="doLogout()">Sign out</button>
    </div>
  </header>

  <div class="page">

    <!-- Watch Folder -->
    <div class="watch-bar">
      <div class="watch-top">
        <span class="watch-label">📂 Watch Folder</span>
        <input id="watch-input" type="text" placeholder="e.g. ~/Downloads or C:\Users\You\Downloads">
        <button class="set-btn" onclick="setWatch()">Set Folder →</button>
      </div>
      <div class="watch-stats" id="watch-stats"></div>
    </div>

    <!-- Metrics -->
    <div class="metrics">
      <div class="metric" style="--m-color:var(--cyan)">
        <div class="lbl">Total Files</div>
        <div class="val" id="m-files">—</div>
        <div class="delta">in watch folder</div>
      </div>
      <div class="metric" style="--m-color:var(--purple)">
        <div class="lbl">Folder Size</div>
        <div class="val" id="m-size">—</div>
        <div class="delta">megabytes</div>
      </div>
      <div class="metric" style="--m-color:var(--orange)">
        <div class="lbl">Duplicates</div>
        <div class="val" id="m-dups">—</div>
        <div class="delta">last scan result</div>
      </div>
      <div class="metric" style="--m-color:var(--red)">
        <div class="lbl">Junk Files</div>
        <div class="val" id="m-junk">—</div>
        <div class="delta">last clean result</div>
      </div>
    </div>

    <div class="sec">⚡ Actions</div>

    <!-- Action Cards -->
    <div class="cards">
      <div class="card">
        <span class="card-icon">📁</span>
        <h3>Organize Files</h3>
        <p>Parallel sorting with MD5 hash cache. Re-runs on an already-organized folder finish in under a second.</p>
        <button class="action-btn" id="btn-organize" onclick="run('organize',this,'m-files','Organized')">
          <span>▶</span> Run Organizer
        </button>
        <div class="pbar" id="pb-organize"><div class="pfill"></div></div>
      </div>
      <div class="card">
        <span class="card-icon">🔍</span>
        <h3>Find Duplicates</h3>
        <p>8-thread parallel content scan. Hash cache means already-seen files are skipped instantly on repeat runs.</p>
        <button class="action-btn" id="btn-duplicates" onclick="run('duplicates',this,'m-dups','Removed')">
          <span>🔍</span> Scan Duplicates
        </button>
        <div class="pbar" id="pb-duplicates"><div class="pfill"></div></div>
      </div>
      <div class="card">
        <span class="card-icon">🗑️</span>
        <h3>Clean Junk</h3>
        <p>Moves .tmp, .log, .cache and .bak clutter to Recycle Bin. Restorable until you empty the bin.</p>
        <button class="action-btn" id="btn-junk" onclick="run('junk',this,'m-junk','Cleaned')">
          <span>🗑️</span> Clean Junk
        </button>
        <div class="pbar" id="pb-junk"><div class="pfill"></div></div>
      </div>
      <div class="card">
        <span class="card-icon">⏱️</span>
        <h3>Auto Mode</h3>
        <p>Background organizer runs every 5 s. Cached dest index makes repeated passes near-instant.</p>
        <button class="action-btn" id="auto-btn" onclick="toggleAuto()">
          <span>▶</span> Enable Auto
        </button>
      </div>
    </div>

    <div class="divider"></div>
    <div class="sec">📡 Live Monitoring</div>

    <!-- Bottom Panels -->
    <div class="bottom">
      <div class="panel">
        <div class="panel-hdr">
          <h3><span class="live-dot"></span> Activity Log</h3>
          <button class="panel-action" onclick="clearLog()">Clear</button>
        </div>
        <ul id="log-list">
          <li><span class="lt">—</span><span class="lm lt-info">Ready. Waiting for action…</span></li>
        </ul>
      </div>
      <div class="panel">
        <div class="panel-hdr">
          <h3>♻️ Recycle Bin</h3>
          <button class="panel-action" onclick="emptyRecycle()">Empty All</button>
        </div>
        <ul id="recycle-list">
          <li><div class="empty-msg"><span>♻️</span><span>Nothing recycled yet</span></div></li>
        </ul>
      </div>
    </div>

  </div>
</div>

<script>
let isDark=true, logPoll=null;
const TICONS={Images:'🖼️',Videos:'🎬',Documents:'📄',Music:'🎵',Archives:'📦',Others:'📎'};

function toast(msg,icon='✅'){
  const d=document.getElementById('toast');
  const el=document.createElement('div');
  el.className='ti';
  el.innerHTML=`<span>${icon}</span><span>${msg}</span>`;
  d.appendChild(el);
  setTimeout(()=>{el.classList.add('fade');setTimeout(()=>el.remove(),300)},3200);
}

function toggleTheme(){
  isDark=!isDark;
  document.documentElement.setAttribute('data-theme',isDark?'dark':'light');
  document.getElementById('theme-btn').textContent=isDark?'🌙 Dark':'☀️ Light';
}

function showTab(t){
  document.getElementById('tab-login').style.display=t==='login'?'':'none';
  document.getElementById('tab-signup').style.display=t==='signup'?'':'none';
  document.querySelectorAll('.auth-tab').forEach((b,i)=>b.classList.toggle('active',(t==='login'&&i===0)||(t==='signup'&&i===1)));
  document.getElementById('auth-err').textContent='';
}
async function doLogin(){
  const u=document.getElementById('l-user').value.trim(),p=document.getElementById('l-pass').value;
  const r=await fetch('/api/login',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({username:u,password:p})}).then(r=>r.json());
  r.ok?showApp(r.user):(document.getElementById('auth-err').textContent=r.error);
}
async function doSignup(){
  const u=document.getElementById('s-user').value.trim(),p=document.getElementById('s-pass').value;
  const r=await fetch('/api/signup',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({username:u,password:p})}).then(r=>r.json());
  r.ok?showApp(r.user):(document.getElementById('auth-err').textContent=r.error);
}
async function doLogout(){await fetch('/api/logout');hideApp();}

function showApp(user){
  document.getElementById('auth-overlay').style.display='none';
  document.getElementById('app').style.display='block';
  document.getElementById('uname').textContent=user;
  refreshInsights(); startLogPoll(); refreshRecycle();
}
function hideApp(){
  document.getElementById('auth-overlay').style.display='flex';
  document.getElementById('app').style.display='none';
  clearInterval(logPoll);
}

async function setWatch(){
  const p=document.getElementById('watch-input').value.trim();
  const r=await fetch('/api/set_watch',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({path:p})}).then(r=>r.json());
  r.ok?(refreshInsights(),toast('Watch folder updated','📂')):toast(r.error||'Invalid path','❌');
}

async function refreshInsights(){
  const d=await fetch('/insights').then(r=>r.json());
  if(d.error)return;
  document.getElementById('m-files').textContent=d.files;
  document.getElementById('m-size').textContent=d.size_mb;
  document.getElementById('watch-input').value=d.path;
  const ws=document.getElementById('watch-stats');
  const entries=Object.entries(d.types||{}).filter(([,v])=>v>0);
  ws.innerHTML=entries.length
    ?entries.map(([k,v])=>`<div class="wstat"><span class="wi">${TICONS[k]||'📎'}</span><strong>${v}</strong> ${k}</div>`).join('')
     +'<div class="wstat"><span class="wi">💾</span><strong>'+d.size_mb+'</strong> MB</div>'
    :'<span style="font-size:12px;color:var(--sub2)">Folder is empty or invalid</span>';
}

async function run(action,btn,metric,label){
  const orig=btn.innerHTML;
  btn.disabled=true;btn.className='action-btn running';btn.innerHTML='<span>⏳</span> Working…';
  const pb=document.getElementById('pb-'+action);
  if(pb)pb.classList.add('show');
  const d=await fetch('/action/'+action).then(r=>r.json()).catch(()=>({error:'failed'}));
  if(pb)pb.classList.remove('show');
  if(d.error){btn.innerHTML='<span>❌</span> Error';btn.disabled=false;btn.className='action-btn';return;}
  document.getElementById(metric).textContent=d.result;
  btn.className='action-btn done';btn.innerHTML='<span>✅</span> '+label+' ('+d.result+')';
  toast(label+' complete — '+d.result+' files','✅');
  await Promise.all([refreshInsights(),pollLogs(),refreshRecycle()]);
  setTimeout(()=>{btn.className='action-btn';btn.innerHTML=orig;btn.disabled=false;},2800);
}

async function toggleAuto(){
  const d=await fetch('/toggle_auto').then(r=>r.json());
  const on=d.auto,btn=document.getElementById('auto-btn');
  btn.className='action-btn'+(on?' auto-on':'');
  btn.innerHTML=on?'<span>⏹</span> Disable Auto':'<span>▶</span> Enable Auto';
  document.getElementById('badge').textContent=on?'Auto on':'Auto off';
  document.getElementById('badge').className='pill '+(on?'on':'off');
  toast('Auto mode '+(on?'enabled':'disabled'),on?'⏱️':'⏹');
}

async function pollLogs(){
  const logs=await fetch('/api/logs').then(r=>r.json()).catch(()=>[]);
  if(!Array.isArray(logs)||!logs.length)return;
  document.getElementById('log-list').innerHTML=logs.map(l=>
    `<li><span class="lt">${l.time}</span><span class="lm lt-${l.type||'info'}">${l.msg}</span></li>`
  ).join('');
}
function startLogPoll(){pollLogs();logPoll=setInterval(pollLogs,1500);}
function clearLog(){document.getElementById('log-list').innerHTML='<li><span class="lt">—</span><span class="lm lt-info">Log cleared</span></li>';}

async function refreshRecycle(){
  const r=await fetch('/api/recycle_list').then(x=>x.json()).catch(()=>({files:[],sizes:[]}));
  const ul=document.getElementById('recycle-list');
  if(!r.files||!r.files.length){
    ul.innerHTML='<li><div class="empty-msg"><span>♻️</span><span>Nothing recycled yet</span></div></li>';return;
  }
  ul.innerHTML=r.files.map((f,i)=>`<li><span class="rname">♻️ ${f}</span><span class="rsize">${r.sizes?.[i]||0} KB</span></li>`).join('');
}
async function emptyRecycle(){
  if(!confirm('Permanently delete all recycled files? This cannot be undone.'))return;
  const r=await fetch('/api/empty_recycle').then(x=>x.json());
  toast('Recycle Bin emptied — '+r.deleted+' files deleted permanently','🗑️');
  refreshRecycle();
}

fetch('/api/me').then(r=>r.json()).then(d=>{if(d.user)showApp(d.user);});
</script>
</body>
</html>"""

if __name__ == "__main__":
    app.run(debug=True, threaded=True)