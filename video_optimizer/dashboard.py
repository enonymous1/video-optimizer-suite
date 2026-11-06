#!/usr/bin/env python3
"""Lightweight dashboard for the pipeline's SQLite state.

Stack choice, deliberately: Flask + Jinja2 (app factory), not FastHTML.
That is the stack you have already built with (ss-sms-br viewer,
208-scan dashboard), and it keeps this dashboard a ~200-line file
instead of a new framework to learn for a queue view. HTMX is used
only for one thing -- polling the summary/queue fragments -- and it
is loaded from CDN with a plain-refresh fallback, so the page still
works with JavaScript disabled (the whole page is server-rendered).

Theme: both pages are theme-aware with the same scheme as the
208-scan / gas-auditor dashboards — CSS variables, OS default via
prefers-color-scheme, a Theme picker (Auto / Light / Dark) in the
header, choice persisted per browser in localStorage under
'hevc-theme', and a pre-paint script so the saved theme applies
before first paint (no white flash). With JavaScript disabled the
picker does nothing and the OS preference still applies via CSS.

Run:
    pip install flask
    video-dashboard --db state.db --port 5000
    # then open http://localhost:5000  (bind 0.0.0.0 in Docker)

Demo mode (no library needed):
    video-dashboard --demo
    # Serves invented sample rows from a throwaway temp DB, with a
    # "Demo mode" banner on the page. It never reads or writes a
    # real state.db, so it is safe to run anywhere and is the
    # source for the README dashboard screenshot.

Routes:
    GET /                 queue table + summary cards, filterable by
                          ?status=pending&candidate=High+Priority&source_kind=camcorder&q=...
    GET /api/summary      JSON summary (also the HTMX poll target)
    GET /api/queue        JSON queue rows (same filters as /)
    GET /file?path=...    one file's detail + attempt history

No actions are exposed: this dashboard is read-only by design. A web
"delete originals" or "re-run encode" button on a headless server is
how libraries get lost. Conversions are started from the CLI / cron,
where --replace and --yes are explicit decisions, not clicks.

Security note, read before binding: there is NO authentication,
TLS, or rate limiting here, and /api/queue returns full filesystem
paths — a library inventory. Bind loopback (127.0.0.1, the
default) for local use; expose it on a LAN only behind a reverse
proxy with auth (or a firewall rule), never by bare --host 0.0.0.0.
"""
from __future__ import annotations

import argparse
import sqlite3
import tempfile
from pathlib import Path

from flask import Flask, jsonify, render_template_string, request

# Theme plumbing, shared by both pages. Tokens are light by
# default; the media query supplies dark when the OS asks for it
# and no explicit choice is stored; the [data-theme] rules come
# last so a stored Light/Dark choice beats the OS. color-scheme
# makes native controls (scrollbars, inputs) follow the theme.
THEME_CSS = """<style>
:root{color-scheme:light;--bg:#ffffff;--fg:#111111;--muted:#555555;--border:#dddddd;--card:#ffffff;--input-bg:#ffffff;--link:#0b5fff;--pre-bg:#f4f4f4;--banner-bg:#fff3cd;--banner-border:#e6c200}
@media (prefers-color-scheme: dark){:root{color-scheme:dark;--bg:#16181d;--fg:#e8e8e8;--muted:#a9a9a9;--border:#3a3d44;--card:#1e2126;--input-bg:#23262b;--link:#7aa5ff;--pre-bg:#23262b;--banner-bg:#3a2f00;--banner-border:#8a7500}}
[data-theme="light"]{color-scheme:light;--bg:#ffffff;--fg:#111111;--muted:#555555;--border:#dddddd;--card:#ffffff;--input-bg:#ffffff;--link:#0b5fff;--pre-bg:#f4f4f4;--banner-bg:#fff3cd;--banner-border:#e6c200}
[data-theme="dark"]{color-scheme:dark;--bg:#16181d;--fg:#e8e8e8;--muted:#a9a9a9;--border:#3a3d44;--card:#1e2126;--input-bg:#23262b;--link:#7aa5ff;--pre-bg:#23262b;--banner-bg:#3a2f00;--banner-border:#8a7500}
body{background:var(--bg);color:var(--fg)}
a{color:var(--link)}
input,select,button{background:var(--input-bg);color:var(--fg);border:1px solid var(--border)}
</style>"""

# Pre-paint: runs in <head> before anything renders, so a saved
# dark choice never flashes white first. Deliberately tiny — it
# only touches documentElement; the picker itself is synced by
# THEME_PICKER_SCRIPT at the end of <body>.
THEME_INIT_SCRIPT = """<script>
try{var _t=localStorage.getItem('hevc-theme')||'auto';
if(_t==='light'||_t==='dark'){document.documentElement.setAttribute('data-theme',_t);}}catch(e){}
</script>"""

THEME_PICKER_HTML = """<span><label for="theme-picker">Theme</label>
<select id="theme-picker" aria-label="Color theme">
<option value="auto">Auto</option><option value="light">Light</option>
<option value="dark">Dark</option></select></span>"""

# Wires the picker and syncs its value on load (the head script
# cannot — the <select> does not exist yet when it runs).
THEME_PICKER_SCRIPT = """<script>
(function(){var KEY='hevc-theme';
function apply(v){var r=document.documentElement;
if(v==='light'||v==='dark'){r.setAttribute('data-theme',v);}
else{r.removeAttribute('data-theme');}
var s=document.getElementById('theme-picker');if(s){s.value=v||'auto';}}
var sel=document.getElementById('theme-picker');
if(sel){sel.addEventListener('change',function(){var v=sel.value;
try{localStorage.setItem(KEY,v);}catch(e){}apply(v);});}
try{apply(localStorage.getItem(KEY)||'auto');}catch(e){apply('auto');}
})();
</script>"""

BASE_TEMPLATE = """
<!doctype html><html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>HEVC Pipeline Queue</title>
<script src="https://unpkg.com/htmx.org@1.9.12"></script>
""" + THEME_INIT_SCRIPT + THEME_CSS + """
<style>
body{font-family:system-ui,sans-serif;max-width:1100px;margin:2rem auto;padding:0 1rem}
table{border-collapse:collapse;width:100%}th,td{border-bottom:1px solid var(--border);padding:.4rem;text-align:left}
.cards{display:flex;gap:1rem;flex-wrap:wrap}.card{border:1px solid var(--border);background:var(--card);border-radius:8px;padding:.8rem 1rem}
form{margin:1rem 0}input,select{padding:.3rem}
</style></head><body>
<div style="display:flex;justify-content:space-between;align-items:center;gap:1rem;flex-wrap:wrap"><h1 style="margin:0">HEVC Pipeline Queue</h1>""" + THEME_PICKER_HTML + """</div>
{% if demo %}<p style="background:var(--banner-bg);border:1px solid var(--banner-border);border-radius:8px;padding:.6rem 1rem"><b>Demo mode</b> — sample data, read-only. This is not your library: run without <code>--demo</code> to see your own state DB.</p>{% endif %}
<div id="summary" hx-get="/api/summary-html" hx-trigger="every 30s" hx-swap="innerHTML">
{{ summary_html|safe }}</div>
<form method="get">
  <input name="q" value="{{ q }}" placeholder="Search filename/path">
  <select name="status"><option value="">All statuses</option>
    {% for s in statuses %}<option value="{{ s }}" {{ 'selected' if s==status else '' }}>{{ s }}</option>{% endfor %}</select>
  <select name="candidate"><option value="">All candidates</option>
    {% for c in candidates %}<option value="{{ c }}" {{ 'selected' if c==candidate else '' }}>{{ c }}</option>{% endfor %}</select>
  <select name="source_kind"><option value="">All sources</option>
    {% for k in source_kinds %}<option value="{{ k }}" {{ 'selected' if k==source_kind else '' }}>{{ k }}</option>{% endfor %}</select>
  <button>Filter</button>
</form>
<p>Showing {{ rows|length }} of {{ s.total_files }} file(s) &middot; <a href="/api/queue?status={{ status|urlencode }}&amp;candidate={{ candidate|urlencode }}&amp;source_kind={{ source_kind|urlencode }}&amp;q={{ q|urlencode }}">JSON</a></p>
<table><tr><th>Status</th><th>File</th><th>Source</th><th>Size</th><th>Codec</th><th>Res</th><th>Est. save</th><th>Actual save</th></tr>
{% for r in rows %}<tr>
<td>{{ r.status }}</td>
<td><a href="/file?path={{ r.path|urlencode }}">{{ r.filename or r.path }}</a></td>
<td>{{ r.source_kind or '—' }}</td>
<td>{{ '%.2f'|format(r.size_gb or 0) }} GB</td>
<td>{{ r.video_codec or '?' }}</td><td>{{ r.resolution or '?' }}</td>
<td>{{ '%.2f'|format(r.estimated_savings_gb or 0) }} GB</td>
<td>{{ ('%.2f GB'|format(r.actual_savings_gb)) if r.actual_savings_gb is not none else '—' }}</td>
</tr>{% endfor %}</table>
""" + THEME_PICKER_SCRIPT + """
</body></html>
"""

SUMMARY_TEMPLATE = """
<div class="cards">
<div class="card"><b>{{ s.total_files }}</b> files<br>{{ s.total_gb }} GB scanned</div>
<div class="card"><b>{{ s.total_saved_gb }} GB</b> actually saved</div>
{% for st, v in s.by_status.items() %}<div class="card"><b>{{ v.files }}</b> {{ st }}<br>{{ v.size_gb }} GB</div>{% endfor %}
</div>
"""

DETAIL_TEMPLATE = """
<!doctype html><html><head><meta charset="utf-8"><title>File detail</title>
""" + THEME_INIT_SCRIPT + THEME_CSS + """
<style>body{font-family:system-ui,sans-serif;max-width:900px;margin:2rem auto;padding:0 1rem}pre{background:var(--pre-bg);padding:1rem;overflow:auto}</style>
</head><body><div style="display:flex;justify-content:space-between;align-items:center;gap:1rem;flex-wrap:wrap"><p style="margin:0"><a href="/">← Queue</a></p>""" + THEME_PICKER_HTML + """</div><h1>{{ row.filename or row.path }}</h1>
<pre>{{ row|tojson(indent=2) }}</pre><h2>Attempts</h2><ul>
{% for a in attempts %}<li>{{ a.finished_at }} — <b>{{ a.status }}</b> {{ a.detail or '' }}</li>{% else %}<li>No attempts yet.</li>{% endfor %}</ul>
""" + THEME_PICKER_SCRIPT + """
</body></html>
"""


def _connect(db_path: Path) -> sqlite3.Connection:
    # 30 s, not SQLite's 5 s default: the converter holds write locks
    # for whole encodes, and a dashboard query timing out mid-encode
    # is the most common 500 this view produces. A busy database
    # still surfaces as a 503 (see the error handler in create_app),
    # not a stack trace.
    conn = sqlite3.connect(str(db_path), timeout=30)
    conn.row_factory = sqlite3.Row
    return conn


def _summary(conn: sqlite3.Connection) -> dict:
    rows = conn.execute(
        "SELECT status, COUNT(*) n, COALESCE(SUM(size_gb),0) gb,"
        " COALESCE(SUM(actual_savings_gb),0) saved FROM files"
        " GROUP BY status").fetchall()
    total = conn.execute(
        "SELECT COUNT(*) n, COALESCE(SUM(size_gb),0) gb,"
        " COALESCE(SUM(actual_savings_gb),0) saved FROM files").fetchone()
    return {"by_status": {r["status"]: {"files": r["n"],
                                        "size_gb": round(r["gb"], 2),
                                        "saved_gb": round(r["saved"], 2)}
                          for r in rows},
            "total_files": total["n"], "total_gb": round(total["gb"], 2),
            "total_saved_gb": round(total["saved"], 2)}


def _has_column(conn: sqlite3.Connection, column: str) -> bool:
    """True when *column* exists on files (old DBs predate source_kind)."""
    return any(r[1] == column
               for r in conn.execute("PRAGMA table_info(files)"))


def _queue(conn: sqlite3.Connection, status: str, candidate: str,
           q: str, limit: int = 500, source_kind: str = "") -> list[dict]:
    sql = "SELECT * FROM files WHERE 1=1"
    params: list = []
    if status:
        sql += " AND status = ?"
        params.append(status)
    if candidate:
        sql += " AND candidate = ?"
        params.append(candidate)
    if source_kind and _has_column(conn, "source_kind"):
        sql += " AND source_kind = ?"
        params.append(source_kind)
    if q:
        # Escape LIKE wildcards in the user's term: without this, a
        # search for "%" matches every row (filter bypass, not
        # injection — the parameters themselves are already safe).
        q_esc = (q.replace("\\", "\\\\").replace("%", "\\%")
                  .replace("_", "\\_"))
        sql += " AND (filename LIKE ? ESCAPE '\\' OR path LIKE ? ESCAPE '\\')"
        params += [f"%{q_esc}%", f"%{q_esc}%"]
    sql += " ORDER BY COALESCE(estimated_savings_gb,0) DESC LIMIT ?"
    params.append(limit)
    return [dict(r) for r in conn.execute(sql, params)]


# Demo dataset: invented titles under /demo/library, one row per
# status and source kind, so every filter dropdown has something
# to select. Sizes are plausible library numbers; nothing here
# comes from a real library, and the DB it lands in is throwaway.
DEMO_ROWS: list[tuple] = [
    ("/demo/library/Sample Film (2021).mkv", "Sample Film (2021).mkv",
     "pending", "High Priority", "flat", 2.47, "H.264", "1920x1080",
     1.45, None),
    ("/demo/library/Sample Series S01E01.mkv", "Sample Series S01E01.mkv",
     "pending", "Medium", "flat", 1.80, "H.264", "1920x1080", 0.62, None),
    ("/demo/library/Sample Film (2019).mkv", "Sample Film (2019).mkv",
     "converted", "High Priority", "flat", 2.10, "HEVC", "1920x1080",
     1.05, 1.08),
    ("/demo/library/dvd/VIDEO_TS/Sample Disc.mkv", "Sample Disc.mkv",
     "verified", "Medium", "dvd", 1.20, "MPEG-2", "720x480", 0.55, 0.58),
    ("/demo/library/camcorder/Sample Tape 01.m2ts", "Sample Tape 01.m2ts",
     "failed", "Medium", "camcorder", 3.40, "H.264", "1920x1080",
     1.70, None),
    ("/demo/library/Already Small.mkv", "Already Small.mkv",
     "skipped", "Low", "flat", 0.60, "HEVC", "1920x1080", 0.05, None),
]

DEMO_ATTEMPTS: list[tuple] = [
    # (path, finished_at, status, detail)
    ("/demo/library/Sample Film (2019).mkv", "2026-10-30T12:00:00Z",
     "converted", "CRF 24, x265, verified"),
    ("/demo/library/camcorder/Sample Tape 01.m2ts", "2026-10-30T13:00:00Z",
     "failed", "ffmpeg exited 1: corrupt frame at 00:04:12"),
]


def write_demo_db(db_path: Path) -> Path:
    """Create a demo state DB at *db_path* and return it.

    Uses the same minimal files/attempts shape the dashboard reads
    (see tests/test_dashboard.py), so the demo page exercises the
    real queries, filters, and detail view — just on fake rows.
    """
    conn = sqlite3.connect(str(db_path))
    try:
        conn.execute("CREATE TABLE files (path TEXT, filename TEXT, status TEXT,"
                     " candidate TEXT, source_kind TEXT, size_gb REAL,"
                     " video_codec TEXT, resolution TEXT,"
                     " estimated_savings_gb REAL, actual_savings_gb REAL)")
        conn.execute("CREATE TABLE attempts (id INTEGER PRIMARY KEY, path TEXT,"
                     " finished_at TEXT, status TEXT, detail TEXT)")
        conn.executemany("INSERT INTO files VALUES (?,?,?,?,?,?,?,?,?,?)",
                         DEMO_ROWS)
        conn.executemany(
            "INSERT INTO attempts (path, finished_at, status, detail)"
            " VALUES (?,?,?,?)", DEMO_ATTEMPTS)
        conn.commit()
    finally:
        conn.close()
    return db_path


def create_app(db_path: Path, demo: bool = False) -> Flask:
    app = Flask(__name__)
    # Force Jinja autoescaping ON. These templates are string
    # templates (render_template_string), which have no filename, so
    # Flask's default extension-based autoescape selection leaves
    # them UNESCAPED: a filename like '"><svg onload=x>' from disk,
    # or a ?q= value reflected into the search box, would render as
    # live HTML. With autoescape forced on, {{ summary_html|safe }}
    # stays intentional (that fragment is rendered by this same
    # engine, so its own variables are escaped before insertion).
    # If this ever moves to templates/*.html files, this line becomes
    # redundant — do not delete it until then.
    app.jinja_env.autoescape = True
    app.config["DB_PATH"] = Path(db_path)
    app.config["DEMO"] = demo

    @app.errorhandler(sqlite3.OperationalError)
    def _db_busy(_exc: Exception) -> tuple[str, int]:
        return ("Database is busy (the converter holds the write lock); "
                "wait a moment and refresh."), 503

    @app.get("/")
    def index() -> str:
        status = request.args.get("status", "")
        candidate = request.args.get("candidate", "")
        source_kind = request.args.get("source_kind", "")
        q = request.args.get("q", "")
        conn = _connect(app.config["DB_PATH"])
        try:
            statuses = [r[0] for r in conn.execute(
                "SELECT DISTINCT status FROM files ORDER BY status")]
            candidates = [r[0] for r in conn.execute(
                "SELECT DISTINCT candidate FROM files WHERE candidate IS NOT NULL"
                " ORDER BY candidate")]
            source_kinds = ([r[0] for r in conn.execute(
                "SELECT DISTINCT source_kind FROM files "
                "WHERE source_kind IS NOT NULL ORDER BY source_kind")]
                if _has_column(conn, "source_kind") else [])
            s = _summary(conn)
            rows = _queue(conn, status, candidate, q, source_kind=source_kind)
            summary_html = render_template_string(SUMMARY_TEMPLATE, s=s)
            return render_template_string(
                BASE_TEMPLATE, summary_html=summary_html, rows=rows, s=s,
                statuses=statuses, candidates=candidates,
                source_kinds=source_kinds,
                status=status, candidate=candidate,
                source_kind=source_kind, q=q,
                demo=app.config["DEMO"])
        finally:
            conn.close()

    @app.get("/api/summary")
    def api_summary() -> object:
        conn = _connect(app.config["DB_PATH"])
        try:
            return jsonify(_summary(conn))
        finally:
            conn.close()

    @app.get("/api/summary-html")
    def api_summary_html() -> str:
        conn = _connect(app.config["DB_PATH"])
        try:
            return render_template_string(SUMMARY_TEMPLATE, s=_summary(conn))
        finally:
            conn.close()

    @app.get("/api/queue")
    def api_queue() -> object:
        conn = _connect(app.config["DB_PATH"])
        try:
            return jsonify(_queue(conn, request.args.get("status", ""),
                                  request.args.get("candidate", ""),
                                  request.args.get("q", ""),
                                  source_kind=request.args.get("source_kind", "")))
        finally:
            conn.close()

    @app.get("/file")
    def file_detail() -> str:
        path = request.args.get("path", "")
        conn = _connect(app.config["DB_PATH"])
        try:
            row = conn.execute("SELECT * FROM files WHERE path = ?",
                               (path,)).fetchone()
            if row is None:
                return "File not in state DB", 404
            attempts = [dict(r) for r in conn.execute(
                "SELECT * FROM attempts WHERE path = ?"
                " ORDER BY id DESC LIMIT 50", (path,))]
            return render_template_string(DETAIL_TEMPLATE, row=dict(row),
                                          attempts=attempts)
        finally:
            conn.close()

    return app


def main() -> int:
    ap = argparse.ArgumentParser(description="HEVC pipeline dashboard.")
    ap.add_argument("--db", type=Path, default=None,
                    help="state DB to show (default: state.db)")
    ap.add_argument("--demo", action="store_true",
                    help="serve invented sample rows from a throwaway"
                    " temp DB instead of a real state DB; --db is"
                    " ignored in demo mode")
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=5000)
    args = ap.parse_args()
    if args.demo:
        if args.db is not None:
            print("NOTE: --demo given, ignoring --db.")
        # The TemporaryDirectory must outlive app.run(), so the
        # server is started inside the context, not after it.
        with tempfile.TemporaryDirectory(prefix="hevc-demo-") as td:
            db_path = write_demo_db(Path(td) / "demo.db")
            print("Demo mode: sample data only, nothing is read from"
                  " or written to a real state DB.")
            app = create_app(db_path, demo=True)
            app.run(host=args.host, port=args.port)
        return 0
    db_path = args.db if args.db is not None else Path("state.db")
    if not db_path.is_file():
        print(f"NOTE: state DB not found yet: {db_path} "
              f"(run video-pipeline or video-state import first; "
              f"the dashboard will show empty tables until then.)")
    app = create_app(db_path)
    app.run(host=args.host, port=args.port)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
