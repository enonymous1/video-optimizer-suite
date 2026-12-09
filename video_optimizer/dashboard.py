#!/usr/bin/env python3
"""Lightweight dashboard for the pipeline's SQLite state.

Stack choice, deliberately: Flask + Jinja2 (app factory), not FastHTML.
That is the stack you have already built with (ss-sms-br viewer,
208-scan dashboard), and it keeps this dashboard a ~200-line file
instead of a new framework to learn for a queue view. HTMX polls
the summary and run-history fragments; Chart.js draws the queue
charts. Both are vendored in video_optimizer/static/ (no CDN), and
every page is server-rendered, so it still works with JavaScript
disabled.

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
    GET /runs             run history (safe actions only, see below)
    POST /api/run/scan    run video-scan (single/batch/dir) in background
    POST /api/run/convert-dry-run
                          run hevc-convert --dry-run in background
    POST /api/run/stills  run video-stills (single/batch/compare) in bg
    POST /api/run/padding-preview
                          run video-padding-trim preview (never applies)
    GET /runs/<id>/review padding preview review: proposal, stills,
                          clip (loopback-only, like the runs)
    GET /api/runs[/<id>]  run status + live captured output (JSON)

Safe actions (v2.7.0): the queue view stays read-only for the
library itself, but the dashboard can now START the three safe
scripts — scan, stills, and a convert dry-run — from a form, so
the CLI is not the only way in. What it can never do from a
click: a real encode, a swap, or a replace. Real converts stay
CLI / cron, where --replace and --yes are explicit decisions,
not clicks. Every run is a background subprocess whose command
and captured output are shown on /runs, so a click leaves the
same audit trail as a terminal command.
Guards, all three, or the run is refused (403, nothing started):
  1. demo mode never runs anything (invented rows, no library);
  2. the request must come from loopback (127.0.0.1 / ::1 /
     localhost) — a LAN browser hitting this dashboard gets a
     refusal, not a run, even if the bind was opened up;
  3. only the allowlisted flags below are accepted; anything
     else (notably --replace, --yes, --purge-backup, --overwrite
     for the converter, --remove-converted) is rejected before
     a subprocess exists. Paths are passed as argv, never through
     a shell, so a path cannot smuggle a flag in.

Security note, read before binding: there is NO authentication,
TLS, or rate limiting here, and /api/queue returns full filesystem
paths — a library inventory. Bind loopback (127.0.0.1, the
default) for local use; expose it on a LAN only behind a reverse
proxy with auth (or a firewall rule), never by bare --host 0.0.0.0.
The run endpoints are the reason the loopback rule is now a
refusal, not just advice: with actions on board, a non-loopback
request must not be able to start work.
"""
from __future__ import annotations

import argparse
import hashlib
import itertools
import json
import re
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

from flask import Flask, jsonify, render_template_string, request, send_file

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
/* AdminLTE-style theme menu: icon button + Light/Dark/Auto
   dropdown, checkmark on the active mode (standing standard
   2026-12-07). Auto is the default and follows the OS. */
.theme-menu{position:relative;display:inline-block}
.theme-menu>button{display:inline-flex;align-items:center;gap:.4rem;padding:.35rem .6rem;border-radius:6px;cursor:pointer}
.theme-menu svg{width:16px;height:16px;flex:none}
.theme-menu-list{position:absolute;right:0;top:calc(100% + 4px);z-index:20;min-width:150px;background:var(--card);border:1px solid var(--border);border-radius:8px;padding:.3rem;box-shadow:0 6px 24px rgba(0,0,0,.25)}
.theme-menu-list[hidden]{display:none}
.theme-menu-list button{display:flex;align-items:center;gap:.5rem;width:100%;padding:.4rem .5rem;border:none;background:transparent;border-radius:6px;cursor:pointer;text-align:left}
.theme-menu-list button:hover{background:var(--pre-bg)}
.theme-check{margin-left:auto;visibility:hidden}
.theme-menu-list button[aria-checked="true"] .theme-check{visibility:visible}
/* Top navigation, same on every page. */
.top-nav{display:flex;gap:.5rem;flex-wrap:wrap;margin:1rem 0}
.top-nav a{border:1px solid var(--border);border-radius:999px;padding:.35rem .8rem;text-decoration:none;color:var(--fg);background:var(--card)}
.top-nav a[aria-current="page"]{background:var(--link);color:var(--bg);border-color:var(--link);font-weight:600}
</style>"""

# Pre-paint: runs in <head> before anything renders, so a saved
# dark choice never flashes white first. Deliberately tiny — it
# only touches documentElement; the picker itself is synced by
# THEME_PICKER_SCRIPT at the end of <body>.
THEME_INIT_SCRIPT = """<script>
try{var _t=localStorage.getItem('hevc-theme')||'auto';
if(_t==='light'||_t==='dark'){document.documentElement.setAttribute('data-theme',_t);}}catch(e){}
</script>"""

_ICON_SUN = ('<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" '
             'stroke-width="2" stroke-linecap="round" aria-hidden="true">'
             '<circle cx="12" cy="12" r="4"/><path d="M12 2v2M12 20v2'
             'M4.9 4.9l1.4 1.4M17.7 17.7l1.4 1.4M2 12h2M20 12h2'
             'M4.9 19.1l1.4-1.4M17.7 6.3l1.4-1.4"/></svg>')
_ICON_MOON = ('<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" '
              'stroke-width="2" stroke-linecap="round" '
              'stroke-linejoin="round" aria-hidden="true">'
              '<path d="M21 12.8A9 9 0 1 1 11.2 3a7 7 0 0 0 9.8 9.8z"/></svg>')
_ICON_AUTO = ('<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" '
              'stroke-width="2" aria-hidden="true">'
              '<circle cx="12" cy="12" r="9"/>'
              '<path d="M12 3a9 9 0 0 1 0 18z" fill="currentColor" '
              'stroke="none"/></svg>')

THEME_PICKER_HTML = (
    '<span class="theme-menu">'
    '<button type="button" id="theme-picker" aria-haspopup="menu" '
    'aria-expanded="false" aria-label="Color theme">'
    '<span id="theme-picker-icon">' + _ICON_AUTO + '</span>'
    '<span id="theme-picker-label">Auto</span>'
    '<span aria-hidden="true">&#9662;</span></button>'
    '<span class="theme-menu-list" id="theme-menu-list" role="menu" hidden>'
    '<button type="button" role="menuitemradio" aria-checked="false" '
    'data-theme-option="light">' + _ICON_SUN +
    'Light<span class="theme-check" aria-hidden="true">&#10003;</span></button>'
    '<button type="button" role="menuitemradio" aria-checked="false" '
    'data-theme-option="dark">' + _ICON_MOON +
    'Dark<span class="theme-check" aria-hidden="true">&#10003;</span></button>'
    '<button type="button" role="menuitemradio" aria-checked="true" '
    'data-theme-option="auto">' + _ICON_AUTO +
    'Auto<span class="theme-check" aria-hidden="true">&#10003;</span></button>'
    '</span></span>')

# Wires the theme menu and syncs it on load (the head script
# cannot — the button does not exist yet when it runs). The
# stored value is the MODE (light/dark/auto), never the
# resolved theme, so Auto keeps following the OS. Icon markup
# is cloned from the menu options, so it lives in one place.
THEME_PICKER_SCRIPT = """<script>
(function(){var KEY='hevc-theme';
var btn=document.getElementById('theme-picker');
var list=document.getElementById('theme-menu-list');
if(!btn||!list){return;}
var options=list.querySelectorAll('[data-theme-option]');
function apply(v){var r=document.documentElement;
if(v==='light'||v==='dark'){r.setAttribute('data-theme',v);}
else{r.removeAttribute('data-theme');v='auto';}
options.forEach(function(o){var active=o.getAttribute('data-theme-option')===v;
o.setAttribute('aria-checked',active?'true':'false');
if(active){document.getElementById('theme-picker-icon').innerHTML=
o.querySelector('svg').outerHTML;
document.getElementById('theme-picker-label').textContent=
o.textContent.replace('✓','').trim();}});}
function close(){list.hidden=true;btn.setAttribute('aria-expanded','false');}
btn.addEventListener('click',function(e){e.stopPropagation();
var open=list.hidden;list.hidden=!open;
btn.setAttribute('aria-expanded',open?'true':'false');});
options.forEach(function(o){o.addEventListener('click',function(){
var v=o.getAttribute('data-theme-option');
try{localStorage.setItem(KEY,v);}catch(e){}
apply(v);close();});});
document.addEventListener('click',function(e){
if(!list.hidden&&!list.contains(e.target)){close();}});
document.addEventListener('keydown',function(e){
if(e.key==='Escape'){close();}});
try{apply(localStorage.getItem(KEY)||'auto');}catch(e){apply('auto');}
})();
</script>"""


def _nav_html(active: str = "") -> str:
    """Top navigation shared by every dashboard page."""
    links = [("queue", "/", "Queue"),
             ("runs", "/runs", "Safe runs"),
             ("padding", "/runs#run-padding-preview", "Padding preview")]
    items = "".join(
        f'<a href="{href}"'
        + (' aria-current="page"' if key == active else "")
        + f'>{label}</a>'
        for key, href, label in links)
    return f'<nav class="top-nav" aria-label="Dashboard">{items}</nav>'


BASE_TEMPLATE = """
<!doctype html><html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Video Optimizer Suite — Queue</title>
<script src="/static/htmx.min.js"></script>
<script src="/static/chart.umd.min.js"></script>
""" + THEME_INIT_SCRIPT + THEME_CSS + """
<style>
body{font-family:system-ui,sans-serif;max-width:1100px;margin:2rem auto;padding:0 1rem}
table{border-collapse:collapse;width:100%}th,td{border-bottom:1px solid var(--border);padding:.4rem;text-align:left}
.cards{display:flex;gap:1rem;flex-wrap:wrap}.card{border:1px solid var(--border);background:var(--card);border-radius:8px;padding:.8rem 1rem}
.features-grid{display:grid;grid-template-columns:1fr;gap:1rem;margin:1rem 0}
@media (min-width:760px){.features-grid{grid-template-columns:1fr 1fr}}
.summary-wrap{margin:0 0 1rem}
form{margin:1rem 0}input,select{padding:.3rem}
</style></head><body>
<div style="display:flex;justify-content:space-between;align-items:center;gap:1rem;flex-wrap:wrap"><p style="margin:0;font-size:1.5rem"><a href="/" style="color:var(--fg);text-decoration:none"><b>Video Optimizer Suite</b></a></p>""" + THEME_PICKER_HTML + """</div>
{{ nav_html|safe }}
<h1>Queue</h1>
{% if demo %}<p style="background:var(--banner-bg);border:1px solid var(--banner-border);border-radius:8px;padding:.6rem 1rem"><b>Demo mode</b> — sample data, read-only. This is not your library: run without <code>--demo</code> to see your own state DB.</p>{% endif %}
{% if db_notice %}<p style="background:var(--banner-bg);border:1px solid var(--banner-border);border-radius:8px;padding:.6rem 1rem"><b>No state DB yet</b> — {{ db_notice|e }} The queue below is empty until then, but <a href="/runs">Safe runs</a> (scan, stills, padding preview) work without it.</p>{% endif %}
<div class="cards features-grid" id="features">
<div class="card"><b>Scan one file or a batch</b><br><code>video-scan --file Movie.mkv</code> or <code>--files-from batch.txt</code> — no whole-directory scan needed (v2.5.0).</div>
<div class="card"><b>Smart stills</b><br><code>video-stills --smart</code> keeps scene changes only; <code>--dedup</code> drops near-duplicates (v2.6.0). Expect up to <b>12 stills</b> per file by default (scene changes thinned to 5s apart, then capped — a static/short file yields fewer, duration alone does not add more). Stills are full-resolution JPGs: roughly 0.3–1.1 MB each at 1080p, so up to ~13 MB per movie; 4K frames run several MB each — add <code>--width 1280</code> or <code>--quality 5</code> to shrink them.</div>
<div class="card"><b>Trailing padding check + preview</b><br><code>video-scan --padding-check</code> finds long black / silent runs after the credits (v2.8.0); <code>video-padding-trim</code> previews the proposed cut with stills/clip before any trim (v2.9.0) — trigger and review it from <a href="/runs#run-padding-preview">Safe runs</a> (v2.9.3).</div>
<div class="card"><b>Run from here</b><br><a href="/runs">Safe runs</a> — scan, stills, and a convert dry-run. Loopback-only, never a real encode or replace.</div>
</div>
<div class="summary-wrap" id="summary" hx-get="/api/summary-html" hx-trigger="every 30s" hx-swap="innerHTML">
{{ summary_html|safe }}</div>
{% if chart_json != '{}' %}<div class="features-grid" id="charts">
<div class="card"><b>Files by status</b><div style="position:relative;height:180px"><canvas id="chart-status"></canvas></div></div>
<div class="card"><b>Estimated savings by codec (GB)</b><div style="position:relative;height:180px"><canvas id="chart-codec"></canvas></div></div>
<div class="card"><b>Library size by status (GB)</b><div style="position:relative;height:180px"><canvas id="chart-size"></canvas></div></div>
<div class="card"><b>Estimated savings by resolution (GB)</b><div style="position:relative;height:180px"><canvas id="chart-res"></canvas></div></div>
</div>
<script type="application/json" id="chart-data">{{ chart_json|safe }}</script>
<script>
(function(){var data=JSON.parse(document.getElementById('chart-data').textContent);
var charts=[];
function palette(){var cs=getComputedStyle(document.documentElement);
var link=cs.getPropertyValue('--link').trim()||'#4da3ff';
return [link,'#3fb68b','#e0a458','#d96c6c','#9a7fd4','#5bb8c9','#c9c25b','#8a94a6'];}
function draw(){if(typeof Chart==='undefined'){return;}
charts.forEach(function(c){c.destroy();});charts=[];
var cs=getComputedStyle(document.documentElement);
Chart.defaults.color=cs.getPropertyValue('--fg').trim();
Chart.defaults.borderColor=cs.getPropertyValue('--border').trim();
var pal=palette();
function mk(id,type,labels,values,label){var el=document.getElementById(id);
if(!el||!labels.length){return;}
charts.push(new Chart(el,{type:type,data:{labels:labels,datasets:[{label:label,
data:values,backgroundColor:pal.slice(0,labels.length)}]},
options:{maintainAspectRatio:false,plugins:{legend:{display:type==='doughnut'}}}}));}
mk('chart-status','doughnut',data.status_labels,data.status_files,'Files');
mk('chart-codec','bar',data.codec_labels,data.codec_savings_gb,'Est. savings GB');
mk('chart-size','bar',data.status_labels,data.status_size_gb,'Size GB');
mk('chart-res','bar',data.res_labels,data.res_savings_gb,'Est. savings GB');}
draw();
new MutationObserver(draw).observe(document.documentElement,
{attributes:true,attributeFilter:['data-theme']});
if(window.matchMedia){window.matchMedia('(prefers-color-scheme: dark)')
.addEventListener('change',draw);}})();
</script>
{% endif %}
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
<style>body{font-family:system-ui,sans-serif;max-width:1100px;margin:2rem auto;padding:0 1rem}pre{background:var(--pre-bg);padding:1rem;overflow:auto}</style>
</head><body><div style="display:flex;justify-content:space-between;align-items:center;gap:1rem;flex-wrap:wrap"><p style="margin:0;font-size:1.5rem"><a href="/" style="color:var(--fg);text-decoration:none"><b>Video Optimizer Suite</b></a></p>""" + THEME_PICKER_HTML + """</div>{{ nav_html|safe }}<h1>{{ row.filename or row.path }}</h1>
<pre>{{ row|tojson(indent=2) }}</pre><h2>Attempts</h2><ul>
{% for a in attempts %}<li>{{ a.finished_at }} — <b>{{ a.status }}</b> {{ a.detail or '' }}</li>{% else %}<li>No attempts yet.</li>{% endfor %}</ul>
""" + THEME_PICKER_SCRIPT + """
</body></html>
"""

# The Run section is one <section> so freeze.py can replace it
# wholesale with a static note (a <form> would 404 on Pages).
RUNS_TEMPLATE = """
<!doctype html><html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Safe runs — Video Optimizer Suite</title>
<script src="/static/htmx.min.js"></script>
""" + THEME_INIT_SCRIPT + THEME_CSS + """
<style>
body{font-family:system-ui,sans-serif;max-width:1100px;margin:2rem auto;padding:0 1rem}
.card{border:1px solid var(--border);background:var(--card);border-radius:8px;padding:1rem;margin:1rem 0}
label{display:block;margin:.5rem 0 .2rem}input,select,textarea{padding:.3rem;width:100%;box-sizing:border-box}
button{padding:.4rem 1rem;margin-top:.5rem}pre{background:var(--pre-bg);padding:1rem;overflow:auto;max-height:320px}
/* Command nav: one pill per script + history. With JS, pills
   act as tabs (one form at a time, hash deep-links like
   #run-padding-preview still land on the right form); without
   JS every form shows, stacked, and pills are plain anchors. */
.run-nav{display:flex;gap:1.2rem;flex-wrap:wrap;margin:1rem 0;position:sticky;top:0;background:var(--bg);padding:.5rem 0;z-index:10;border-bottom:1px solid var(--border)}
.run-nav a{padding:.35rem .1rem;text-decoration:none;color:var(--muted);border-bottom:3px solid transparent;margin-bottom:-1px}
.run-nav a[aria-current="true"]{color:var(--fg);border-bottom-color:var(--link);font-weight:600}
@media (min-width:700px){
form.run-form{display:grid;grid-template-columns:1fr 1fr;gap:.6rem 1rem;align-items:end}
form.run-form label{margin:0}
form.run-form label:has(textarea),form.run-form label:has(input[type="checkbox"]){grid-column:1/-1}
form.run-form button{justify-self:start;margin-top:0}
}
</style></head><body>
<div style="display:flex;justify-content:space-between;align-items:center;gap:1rem;flex-wrap:wrap"><p style="margin:0;font-size:1.5rem"><a href="/" style="color:var(--fg);text-decoration:none"><b>Video Optimizer Suite</b></a></p>""" + THEME_PICKER_HTML + """</div>
{{ nav_html|safe }}
<h1>Safe runs</h1>
<p>Start the safe scripts from here. Loopback-only, and never a
real encode, swap, or replace — those stay CLI-only. Pick a
command; each run shows its exact command and live output in
the history below.</p>
{% if demo %}<p style="background:var(--banner-bg);border:1px solid var(--banner-border);border-radius:8px;padding:.6rem 1rem"><b>Demo mode</b> — runs are disabled here. Run the dashboard without <code>--demo</code> to start real runs.</p>{% endif %}
{% if error %}<p style="background:var(--banner-bg);border:1px solid var(--banner-border);border-radius:8px;padding:.6rem 1rem"><b>Run not started:</b> {{ error|e }}</p>{% endif %}
<nav class="run-nav" aria-label="Safe run commands">
<a href="#run-scan" data-run-tab="run-scan">Scan</a>
<a href="#run-convert" data-run-tab="run-convert">Convert preview</a>
<a href="#run-stills" data-run-tab="run-stills">Stills</a>
<a href="#run-padding-preview" data-run-tab="run-padding-preview">Padding preview</a>
<a href="#run-duplicates" data-run-tab="run-duplicates">Duplicates</a>
<a href="#run-history">Run history</a>
</nav>
<section id="run-scan"><div class="card"><h2>Scan</h2>
<p>Probe a directory, file(s), or batch list: codecs, tracks,
bloat flags, estimated HEVC savings, optional black-bar and
trailing-padding checks. Writes a report, changes nothing.</p>
<form class="run-form" method="post" action="/api/run/scan">
<label>Target <select name="target">
<option value="dir">Directory (whole directory)</option>
<option value="file">File(s) — one per line</option>
<option value="files_from">Batch list file (--files-from)</option>
</select></label>
<label>Directory <input name="dir" placeholder="F:\\Media\\Movies"></label>
<label>Files, one per line <textarea name="files" rows="3" placeholder="F:\\Movies\\Movie.mkv"></textarea></label>
<label>Batch list file <input name="files_from" placeholder="batch.txt"></label>
<label>Report output directory <input name="out_dir" value="reports" required></label>
<label>Threads <input name="threads" value="8"></label>
<label>Min size (MB, optional) <input name="min_size_mb" placeholder="0"></label>
<label><input type="checkbox" name="cropdetect" style="width:auto"> Also detect baked-in black bars (--cropdetect, slower)</label>
<label><input type="checkbox" name="padding_check" style="width:auto"> Also check for trailing black / silent padding (--padding-check, whole-file decode, slower)</label>
<button>Run scan</button></form></div></section>
<section id="run-convert"><div class="card"><h2>Convert preview (dry-run only)</h2>
<p>Lists what <i>would</i> convert, with estimated savings. It
encodes nothing — a real convert is still a CLI decision.</p>
<form class="run-form" method="post" action="/api/run/convert-dry-run">
<label>Priority <select name="priority">
<option value="high">high</option><option value="medium">medium</option>
<option value="low">low</option><option value="all">all</option>
</select></label>
<label>Limit (0 = all) <input name="limit" value="0"></label>
<label>Encoder <select name="encoder">
<option value="x265">x265 (CPU)</option><option value="nvenc">NVENC</option><option value="qsv">QSV</option>
</select></label>
<label>CRF / CQ <input name="crf" value="20"></label>
<button>Preview convert</button></form></div></section>
<section id="run-stills"><div class="card"><h2>Stills</h2>
<p>Capture screenshots — smart scene-change or dedup
selection, evenly spaced, or compare original vs converted.</p>
<form class="run-form" method="post" action="/api/run/stills">
<label>Mode <select name="mode">
<option value="single">Single video</option><option value="batch">Batch (one file per line)</option><option value="compare">Compare original vs converted</option>
</select></label>
<label>Video <input name="input" placeholder="Movie.mkv"></label>
<label>Batch inputs, one per line <textarea name="inputs" rows="3"></textarea></label>
<label>Original (compare) <input name="original" placeholder="Movie.mkv"></label>
<label>Converted (compare) <input name="converted" placeholder="converted\\Movie.hevc.mkv"></label>
<label>Stills output directory <input name="out_dir" value="stills" required></label>
<label>Timing <select name="timing">
<option value="smart">Smart — scene changes only</option>
<option value="dedup">Dedup — drop near-duplicates</option>
<option value="count">Evenly spaced (--count)</option>
<option value="interval">Every N seconds (--interval)</option>
</select></label>
<label>Count <input name="count" value="12"></label>
<label>Interval (seconds) <input name="interval" placeholder="30"></label>
<label>Scene threshold (smart, 0–1) <input name="scene_threshold" placeholder="0.4"></label>
<label>Max stills (smart/dedup) <input name="max_stills" placeholder="12"></label>
<label>Min gap in seconds (smart/dedup) <input name="min_gap" placeholder="5"></label>
<button>Run stills</button></form></div></section>
<section id="run-padding-preview"><div class="card"><h2>Padding preview (proposed trim, preview only)</h2>
<p>Checks one file for trailing black / silent padding and
writes preview stills, a short clip spanning the proposed cut,
and a proposal with the exact trim command. It trims nothing —
applying the trim is a CLI decision (<code>--apply-trim</code>).</p>
<form class="run-form" method="post" action="/api/run/padding-preview">
<label>Video <input name="input" placeholder="F:\\Movies\\Stargate (1994).mkv"></label>
<label>Preview output directory <input name="out_dir" value="padding-preview" required></label>
<label>Min overlap to propose a trim (seconds) <input name="padding_min_seconds" placeholder="30"></label>
<label>Preview window either side (seconds) <input name="preview_seconds" placeholder="30"></label>
<label>Manual cut point (optional, seconds or H:MM:SS — overrides detection) <input name="cut_at" placeholder="2:09:41.5"></label>
<label><input type="checkbox" name="regenerate" style="width:auto"> Regenerate preview stills/clip if they already exist in the output directory</label>
<button>Run padding preview</button></form>
<p>When it finishes, use <b>Review preview</b> in the run
history below to see the proposal, stills, and clip here —
no need to dig through the output folder.</p></div></section>
<section id="run-duplicates"><div class="card"><h2>Duplicate checker</h2>
<p>Finds the same episode under different names or encodes:
exact copies, sampled frame fingerprints, and same-SxxEyy
conflicts. Writes a report with a keep recommendation —
deletes nothing.</p>
<form class="run-form" method="post" action="/api/run/duplicates">
<label>Directory <input name="dir" placeholder="I:\\data\\media\\tv\\American Dad! (2005)"></label>
<label>Report output directory <input name="out_dir" value="reports/duplicates" required></label>
<button>Run duplicate check</button></form></div></section>
<h2 id="run-history">Run history</h2>
<div id="run-history-wrap" hx-get="/api/runs-html" hx-trigger="every 3s"
hx-vals="js:{sig:document.getElementById('run-history-inner').dataset.sig}"
hx-swap="innerHTML">{{ history_html|safe }}</div>
<p>Run output updates here live while a run is going — no page reload.</p>
<script>
(function(){var tabs=document.querySelectorAll('[data-run-tab]');
if(!tabs.length){return;}
function show(id){var found=false;
tabs.forEach(function(a){var on=a.getAttribute('data-run-tab')===id;
a.setAttribute('aria-current',on?'true':'false');
var sec=document.getElementById(a.getAttribute('data-run-tab'));
if(sec){sec.hidden=!on;if(on){found=true;}}});
return found;}
function fromHash(){var id=(location.hash||'').slice(1);
if(!show(id)){show('run-scan');}}
tabs.forEach(function(a){a.addEventListener('click',function(){
show(a.getAttribute('data-run-tab'));});});
window.addEventListener('hashchange',fromHash);
fromHash();})();
</script>
""" + THEME_PICKER_SCRIPT + """
</body></html>
"""


RUN_HISTORY_TEMPLATE = """<div id="run-history-inner" data-sig="{{ sig }}">
{% for r in runs %}<div class="card"><b>{{ r.id }}</b> — {{ r.kind }} — <b>{{ r.status }}</b>
{% if r.exit_code is not none %} (exit {{ r.exit_code }}){% endif %}
{% if r.kind == 'padding_trim' %} · <a href="/runs/{{ r.id }}/review">Review preview</a>{% endif %}<br>
<code>{{ ' '.join(r.argv)|e }}</code>
{% if r.output %}<pre>{{ r.output|e }}</pre>{% endif %}
{% if r.error %}<p>{{ r.error|e }}</p>{% endif %}</div>
{% else %}<p>No runs yet in this dashboard session.</p>{% endfor %}
</div>"""


ERROR_TEMPLATE = """
<!doctype html><html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Video Optimizer Suite</title>
""" + THEME_INIT_SCRIPT + THEME_CSS + """
<style>body{font-family:system-ui,sans-serif;max-width:1100px;margin:2rem auto;padding:0 1rem}</style>
</head><body>
<div style="display:flex;justify-content:space-between;align-items:center;gap:1rem;flex-wrap:wrap"><p style="margin:0;font-size:1.5rem"><a href="/" style="color:var(--fg);text-decoration:none"><b>Video Optimizer Suite</b></a></p>""" + THEME_PICKER_HTML + """</div>
{{ nav_html|safe }}
<p style="background:var(--banner-bg);border:1px solid var(--banner-border);border-radius:8px;padding:.6rem 1rem">{{ message|e }}</p>
<p><a href="/">Queue</a> · <a href="/runs">Safe runs</a> (scan, stills, padding preview — these work without the state DB)</p>
""" + THEME_PICKER_SCRIPT + """
</body></html>
"""

REVIEW_TEMPLATE = """
<!doctype html><html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Padding preview review — Video Optimizer Suite</title>
""" + THEME_INIT_SCRIPT + THEME_CSS + """
<style>
body{font-family:system-ui,sans-serif;max-width:1100px;margin:2rem auto;padding:0 1rem}
.card{border:1px solid var(--border);background:var(--card);border-radius:8px;padding:1rem;margin:1rem 0}
pre{background:var(--pre-bg);padding:1rem;overflow:auto}
.stills{display:flex;gap:1rem;flex-wrap:wrap}
.stills figure{margin:0;max-width:260px}
.stills img{width:100%;border:1px solid var(--border);border-radius:6px}
.stills figcaption{color:var(--muted);font-size:.9em}
video{max-width:100%;border:1px solid var(--border);border-radius:6px}
</style></head><body>
<div style="display:flex;justify-content:space-between;align-items:center;gap:1rem;flex-wrap:wrap"><p style="margin:0;font-size:1.5rem"><a href="/" style="color:var(--fg);text-decoration:none"><b>Video Optimizer Suite</b></a></p>""" + THEME_PICKER_HTML + """</div>
{{ nav_html|safe }}
<h1>Padding preview review</h1>
<p><b>{{ run.id }}</b> — <b>{{ run.status }}</b>{% if run.exit_code is not none %} (exit {{ run.exit_code }}){% endif %}<br>
<code>{{ ' '.join(run.argv)|e }}</code></p>
{% if manifest %}
<div class="card"><h2>Proposal</h2>
<p><b>{{ manifest.source_name|e }}</b> — duration {{ manifest.duration_s }}s
{% if manifest.video_duration_s %} · video stream {{ manifest.video_duration_s }}s{% endif %}
{% if manifest.audio_duration_s %} · audio stream {{ manifest.audio_duration_s }}s{% endif %}</p>
{% if manifest.padding %}<p>Trailing black {{ manifest.padding.Trailing_Black_Seconds }}s ·
trailing silence {{ manifest.padding.Trailing_Silence_Seconds }}s ·
overlap {{ manifest.padding.Trailing_Black_Silence_Seconds }}s ·
last content {{ manifest.padding.Last_Content_Seconds }}s</p>{% endif %}
{% if manifest.cut_seconds is not none %}
<p><b>Proposed cut: {{ manifest.cut_seconds }}s</b> — {{ manifest.basis|e }}</p>
<p>Exact trim command:<br><code>{{ manifest.trim_command|e }}</code></p>
<p>Go ahead (CLI only — applying is never a dashboard click):<br>
<code>{{ manifest.apply_command|e }}</code></p>
{% else %}
<p><b>No trim proposed</b> — {{ manifest.basis|e }}</p>
<p>To propose a cut manually, re-run the padding preview on
<a href="/runs#run-padding-preview">Safe runs</a> with a manual
cut point.</p>
{% endif %}
{% for w in manifest.warnings or [] %}<p>Warning: {{ w|e }}</p>{% endfor %}
</div>
{% if manifest.preview and manifest.preview.stills %}
<div class="card"><h2>Preview stills</h2><div class="stills">
{% for s in manifest.preview.stills %}
<figure><img src="/runs/{{ run.id }}/preview-file/{{ s.file }}" alt="{{ s.side }} still at {{ s.timestamp_s }}s">
<figcaption>{{ s.side }} · {{ s.timestamp_s }}s</figcaption></figure>
{% endfor %}</div></div>
{% endif %}
{% if manifest.preview and manifest.preview.clip %}
<div class="card"><h2>Preview clip</h2>
<video controls preload="metadata" src="/runs/{{ run.id }}/preview-file/{{ manifest.preview.clip.file }}"></video>
<p>From {{ manifest.preview.clip.start_s }}s, {{ manifest.preview.clip.length_s }}s, spanning the cut point. If the browser cannot play MKV, open <code>{{ manifest.preview.clip.file }}</code> in the preview output directory instead.</p></div>
{% endif %}
{% if manifest.preview and manifest.preview.failures %}
<div class="card"><h2>Preview failures</h2>
{% for f in manifest.preview.failures %}<p>{{ f|e }}</p>{% endfor %}</div>
{% endif %}
{% if proposal_md %}<div class="card"><h2>proposal.md</h2><pre>{{ proposal_md|e }}</pre></div>{% endif %}
{% else %}
<div class="card"><p>No proposal yet — the run is {{ run.status }}.
This page refreshes while it runs.</p>
{% if run.output %}<pre>{{ run.output|e }}</pre>{% endif %}</div>
{% if run.status == 'running' %}<script>setTimeout(function(){location.reload();}, 3000);</script>{% endif %}
{% endif %}
""" + THEME_PICKER_SCRIPT + """
</body></html>
"""

# ---------------------------------------------------------------------------
# Safe run actions (v2.7.0)
# ---------------------------------------------------------------------------
# The dashboard runs the suite's own modules as subprocesses
# (sys.executable -m video_optimizer.<module>), never a shell, so a
# path or value cannot inject a flag. Each action builds its argv
# from an allowlist only; the blocklist is a second gate, so a
# future allowlist slip still cannot smuggle a destructive flag in.
_FORBIDDEN_TOKENS = {
    "--replace", "--yes", "--purge-backup", "--remove-converted",
    "--no-skip-done", "--overwrite", "--apply-trim",
}
_LOOPBACK_HOSTS = {"127.0.0.1", "::1", "localhost", "127.0.0.2"}

_RUNS: dict[str, dict] = {}
_RUNS_LOCK = threading.Lock()
_RUN_COUNTER = itertools.count(1)
_MAX_OUTPUT_CHARS = 20000


def _is_loopback() -> bool:
    """True only for a request that arrived over loopback.

    The Flask test client sets remote_addr to 127.0.0.1, so the
    dashboard tests can exercise the run endpoints; a real LAN
    browser arrives with its LAN address and is refused.
    """
    host = (request.remote_addr or "").strip().lower()
    if host in _LOOPBACK_HOSTS:
        return True
    # IPv6 loopback may arrive bracketed or zone-suffixed.
    return host.startswith(("[::1]", "::1%"))


def _run_allowed(app: Flask) -> tuple[bool, str]:
    """The three run guards, in order. Returns (allowed, reason)."""
    if app.config.get("DEMO"):
        return False, "runs are disabled in demo mode"
    if not _is_loopback():
        return False, "runs are loopback-only"
    return True, ""


def _reject_forbidden(argv: list[str]) -> str | None:
    """Second gate: no argv token may be (or start with) a forbidden flag."""
    for tok in argv:
        base = tok.split("=", 1)[0]
        if base in _FORBIDDEN_TOKENS:
            return f"forbidden flag: {tok}"
    return None


def _clean_path(value: str) -> str:
    """A pasted path, cleaned: whitespace and one pair of
    surrounding quotes stripped. Copying a path out of a CLI
    command brings its quotes with it ("H:\\...\\Stargate.mp4"),
    and the quoted string is not a file that exists -- the
    form should accept what a person pastes."""
    cleaned = (value or "").strip()
    if len(cleaned) >= 2 and cleaned[0] == cleaned[-1] and (
            cleaned[0] in "\"'"):
        cleaned = cleaned[1:-1].strip()
    return cleaned


_PATH_FIELDS = ("input", "out_dir", "dir", "files_from",
                "original", "converted", "cut_at")
_PATH_LIST_FIELDS = ("files", "inputs")


def _clean_form(form) -> dict:
    """Form copy with path fields quote-stripped (see _clean_path)."""
    cleaned = dict(form)
    for field in _PATH_FIELDS:
        if field in cleaned:
            cleaned[field] = _clean_path(cleaned[field])
    for field in _PATH_LIST_FIELDS:
        if field in cleaned:
            cleaned[field] = "\n".join(
                _clean_path(line)
                for line in cleaned[field].splitlines())
    return cleaned


def _validate_path(value: str, *, must_exist: bool = False) -> str | None:
    """A path value is a path, not a flag: reject leading '-' and,
    when must_exist, a path that is not on disk. Returns an error
    string, or None when the value is acceptable."""
    if not value or not value.strip():
        return "empty path"
    if value.strip().startswith("-"):
        return f"path looks like a flag: {value}"
    if must_exist and not Path(value).expanduser().exists():
        return f"not found: {value}"
    return None


def _validate_int(value: str, name: str, *, minimum: int) -> int | str:
    """Parse an int form field; returns the int, or an error string."""
    try:
        n = int(str(value).strip())
    except (TypeError, ValueError):
        return f"{name} must be an integer, got {value!r}"
    if n < minimum:
        return f"{name} must be >= {minimum}, got {n}"
    return n


def _start_run(kind: str, argv: list[str],
               meta: dict | None = None) -> dict:
    """Record a run and start it in a daemon thread. Returns the record.

    Output streams into the record line by line as the subprocess
    produces it, so a minutes-long padding decode shows its
    percent progress on /runs while it runs instead of silence
    until it finishes.
    """
    run_id = f"run-{next(_RUN_COUNTER)}"
    record: dict = {
        "id": run_id, "kind": kind, "argv": argv,
        "status": "running", "started_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "finished_at": None, "exit_code": None,
        "output": "", "error": None,
    }
    if meta:
        record.update(meta)
    with _RUNS_LOCK:
        _RUNS[run_id] = record

    def _finish(status: str, exit_code=None, error=None) -> None:
        with _RUNS_LOCK:
            record["status"] = status
            record["exit_code"] = exit_code
            record["error"] = error
            record["finished_at"] = time.strftime(
                "%Y-%m-%dT%H:%M:%SZ", time.gmtime())

    def _work() -> None:
        try:
            proc = subprocess.Popen(
                argv, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                text=True, encoding="utf-8", errors="replace")
        except OSError as exc:
            _finish("failed", error=str(exc))
            return
        timed_out = threading.Event()

        def _kill() -> None:
            timed_out.set()
            proc.kill()

        timer = threading.Timer(3600, _kill)
        timer.start()
        try:
            assert proc.stdout is not None
            for line in proc.stdout:
                with _RUNS_LOCK:
                    record["output"] = (
                        record["output"] + line)[-_MAX_OUTPUT_CHARS:]
            proc.wait()
        finally:
            timer.cancel()
        if timed_out.is_set():
            _finish("failed", error="timed out after 3600s")
        else:
            _finish("done" if proc.returncode == 0 else "failed",
                    exit_code=proc.returncode)

    threading.Thread(target=_work, daemon=True).start()
    return record


def _build_scan_argv(form) -> tuple[list[str] | None, str | None]:
    """Allowlisted video-scan argv from the run form.

    Exactly one target kind: --dir, --file (repeatable, one per
    line in the form), or --files-from. --out-dir is required so
    a dashboard run never writes a report next to the library by
    accident; --threads / --min-size-mb are validated ints/floats.
    Returns (argv, error).
    """
    target = (form.get("target") or "").strip()
    out_dir = (form.get("out_dir") or "").strip()
    err = _validate_path(out_dir)
    if err:
        return None, f"out_dir: {err}"
    argv = [sys.executable, "-m", "video_optimizer.video_optimizer_scan",
            "--out-dir", out_dir]
    if target == "dir":
        err = _validate_path(form.get("dir") or "", must_exist=True)
        if err:
            return None, err
        argv += ["--dir", form["dir"].strip()]
    elif target == "file":
        files = [ln.strip().strip("\"'") for ln in
                 (form.get("files") or "").splitlines()]
        files = [f for f in files if f]
        if not files:
            return None, "no --file entries given"
        for f in files:
            err = _validate_path(f, must_exist=True)
            if err:
                return None, err
        for f in files:
            argv += ["--file", f]
    elif target == "files_from":
        err = _validate_path(form.get("files_from") or "", must_exist=True)
        if err:
            return None, err
        argv += ["--files-from", form["files_from"].strip()]
    else:
        return None, "target must be dir, file, or files_from"
    threads = _validate_int(form.get("threads") or "8", "--threads", minimum=1)
    if isinstance(threads, str):
        return None, threads
    argv += ["--threads", str(threads)]
    min_size = (form.get("min_size_mb") or "").strip()
    if min_size:
        try:
            mb = float(min_size)
        except ValueError:
            return None, f"--min-size-mb must be a number, got {min_size!r}"
        if mb < 0:
            return None, "--min-size-mb must be >= 0"
        argv += ["--min-size-mb", str(mb)]
    if form.get("cropdetect"):
        argv += ["--cropdetect"]
    if form.get("padding_check"):
        argv += ["--padding-check"]
    return argv, _reject_forbidden(argv)


def _build_convert_dry_run_argv(form, db_path: Path) -> tuple[list[str] | None, str | None]:
    """Allowlisted hevc-convert --dry-run argv. No real encode here:
    the dry run lists what WOULD convert, with estimated savings,
    and touches nothing. A real convert stays CLI-only."""
    argv = [sys.executable, "-m", "video_optimizer.hevc_convert",
            "--db", str(db_path), "--dry-run"]
    priority = (form.get("priority") or "high").strip()
    if priority not in ("high", "medium", "low", "all"):
        return None, f"priority must be high/medium/low/all, got {priority!r}"
    argv += ["--priority", priority]
    limit = _validate_int(form.get("limit") or "0", "--limit", minimum=0)
    if isinstance(limit, str):
        return None, limit
    if limit:
        argv += ["--limit", str(limit)]
    encoder = (form.get("encoder") or "x265").strip()
    if encoder not in ("x265", "nvenc", "qsv"):
        return None, f"encoder must be x265/nvenc/qsv, got {encoder!r}"
    argv += ["--encoder", encoder]
    crf = _validate_int(form.get("crf") or "20", "--crf", minimum=0)
    if isinstance(crf, str):
        return None, crf
    argv += ["--crf", str(crf)]
    return argv, _reject_forbidden(argv)


def _build_stills_argv(form) -> tuple[list[str] | None, str | None]:
    """Allowlisted video-stills argv from the run form.

    Modes: single (one --input), batch --inputs (one per line),
    compare (--original + --converted). Timing is exactly one of
    --count / --interval / --smart / --dedup; the smart knobs
    (--scene-threshold, --max-stills, --min-gap) are validated
    here, so a bad value is a 400, not a crashed subprocess.
    """
    mode = (form.get("mode") or "single").strip()
    out_dir = (form.get("out_dir") or "").strip()
    err = _validate_path(out_dir)
    if err:
        return None, f"out_dir: {err}"
    argv = [sys.executable, "-m", "video_optimizer.stills", mode,
            "--out-dir", out_dir]
    if mode == "single":
        err = _validate_path(form.get("input") or "", must_exist=True)
        if err:
            return None, err
        argv += ["--input", form["input"].strip()]
    elif mode == "batch":
        inputs = [ln.strip().strip("\"'") for ln in
                  (form.get("inputs") or "").splitlines()]
        inputs = [f for f in inputs if f]
        if not inputs:
            return None, "no batch inputs given"
        for f in inputs:
            err = _validate_path(f, must_exist=True)
            if err:
                return None, err
        argv += ["--inputs", *inputs]
    elif mode == "compare":
        for field in ("original", "converted"):
            err = _validate_path(form.get(field) or "", must_exist=True)
            if err:
                return None, err
        argv += ["--original", form["original"].strip(),
                 "--converted", form["converted"].strip()]
    else:
        return None, "mode must be single, batch, or compare"
    timing = (form.get("timing") or "smart").strip()
    if timing == "smart":
        argv += ["--smart"]
    elif timing == "dedup":
        argv += ["--dedup"]
    elif timing == "count":
        count = _validate_int(form.get("count") or "12", "--count", minimum=1)
        if isinstance(count, str):
            return None, count
        argv += ["--count", str(count)]
    elif timing == "interval":
        try:
            seconds = float((form.get("interval") or "").strip())
        except ValueError:
            return None, "--interval must be a number"
        if seconds <= 0:
            return None, "--interval must be > 0"
        argv += ["--interval", str(seconds)]
    else:
        return None, "timing must be smart, dedup, count, or interval"
    if timing in ("smart", "dedup"):
        threshold = (form.get("scene_threshold") or "").strip()
        if threshold:
            try:
                th = float(threshold)
            except ValueError:
                return None, "--scene-threshold must be a number"
            if not 0 < th <= 1:
                return None, "--scene-threshold must be in (0, 1]"
            argv += ["--scene-threshold", str(th)]
        max_stills = (form.get("max_stills") or "").strip()
        if max_stills:
            n = _validate_int(max_stills, "--max-stills", minimum=1)
            if isinstance(n, str):
                return None, n
            argv += ["--max-stills", str(n)]
        min_gap = (form.get("min_gap") or "").strip()
        if min_gap:
            try:
                gap = float(min_gap)
            except ValueError:
                return None, "--min-gap must be a number"
            if gap < 0:
                return None, "--min-gap must be >= 0"
            argv += ["--min-gap", str(gap)]
    return argv, _reject_forbidden(argv)


def _build_duplicates_argv(form) -> tuple[list[str] | None, str | None]:
    err = _validate_path(form.get("dir") or "", must_exist=True)
    if err:
        return None, err
    out_dir = (form.get("out_dir") or "").strip()
    err = _validate_path(out_dir)
    if err:
        return None, err
    return [sys.executable, "-m", "video_optimizer.dupes",
            "--dir", form["dir"].strip(),
            "--out-dir", out_dir], None


def _build_padding_preview_argv(form) -> tuple[list[str] | None, str | None]:
    """Allowlisted video-padding-trim PREVIEW argv from the run form.

    Preview only, by construction: --apply-trim is not in the
    allowlist and is also a forbidden token, so a dashboard click
    can generate stills/clip/proposal but can never write the
    trimmed file. Applying stays CLI-only.
    """
    err = _validate_path(form.get("input") or "", must_exist=True)
    if err:
        return None, err
    out_dir = (form.get("out_dir") or "").strip()
    err = _validate_path(out_dir)
    if err:
        return None, f"out_dir: {err}"
    argv = [sys.executable, "-m", "video_optimizer.padding_trim",
            "--file", form["input"].strip(), "--out-dir", out_dir]
    for field, flag, lo, hi, lo_inclusive in (
            ("padding_min_seconds", "--padding-min-seconds", 0, None, False),
            ("preview_seconds", "--preview-seconds", 5, 120, True)):
        raw = (form.get(field) or "").strip()
        if not raw:
            continue
        try:
            value = float(raw)
        except ValueError:
            return None, f"{flag} must be a number"
        if (value < lo if lo_inclusive else value <= lo) or (
                hi is not None and value > hi):
            return None, f"{flag} out of range: {value}"
        argv += [flag, str(value)]
        if flag == "--padding-min-seconds" and value < 5:
            # Detect threshold must not exceed the flag threshold.
            argv += ["--padding-detect-seconds", str(value)]
    cut_at = (form.get("cut_at") or "").strip()
    if cut_at:
        if not re.fullmatch(
                r"[0-9]+([.][0-9]+)?"
                r"|[0-9]+:[0-5][0-9](:[0-5][0-9]([.][0-9]+)?)?",
                cut_at):
            return None, ("cut_at must be seconds, M:SS, or H:MM:SS, "
                          f"got {cut_at!r}")
        argv += ["--cut-at", cut_at]
    if form.get("regenerate"):
        # Preview-only overwrite: regenerates stills/clip in the
        # out-dir. --apply-trim stays forbidden below, so this can
        # never write a trimmed file or touch the input.
        argv.append("--overwrite")
    return argv, _reject_forbidden(
        [tok for tok in argv if tok != "--overwrite"])


def _connect(db_path: Path) -> sqlite3.Connection:
    # Read-only: the queue view never writes the state DB, and
    # mode=ro means a missing DB raises instead of sqlite silently
    # creating an empty file that then fails every query with
    # "no such table" (misreported as "database is busy" until
    # v2.9.4 -- the fresh-extract landing page).
    # 30 s timeout, not SQLite's 5 s default: the converter holds
    # write locks for whole encodes. A genuinely busy database
    # surfaces as a themed 503 (see create_app), not a stack trace.
    uri = Path(db_path).resolve().as_uri() + "?mode=ro"
    conn = sqlite3.connect(uri, timeout=30, uri=True)
    conn.row_factory = sqlite3.Row
    return conn


_EMPTY_SUMMARY = {"by_status": {}, "total_files": 0, "total_gb": 0,
                  "total_saved_gb": 0}


def _db_error_kind(exc: Exception) -> str:
    """Classify a sqlite OperationalError: 'busy' (locked, retry),
    'missing' (no DB / not initialized yet), or 'other'."""
    msg = str(exc).lower()
    if "locked" in msg or "busy" in msg:
        return "busy"
    if "no such table" in msg or "unable to open" in msg:
        return "missing"
    return "other"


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


def _chart_data(conn: sqlite3.Connection, summary: dict) -> dict:
    """Queue chart series: status counts/size from the summary,
    estimated savings grouped by codec and by resolution."""
    by_status = summary["by_status"]
    codec = conn.execute(
        "SELECT COALESCE(video_codec,'unknown') c,"
        " COALESCE(SUM(estimated_savings_gb),0) gb FROM files"
        " GROUP BY c ORDER BY gb DESC").fetchall()
    res = conn.execute(
        "SELECT COALESCE(resolution,'unknown') r,"
        " COALESCE(SUM(estimated_savings_gb),0) gb FROM files"
        " GROUP BY r ORDER BY gb DESC").fetchall()
    return {
        "status_labels": list(by_status),
        "status_files": [v["files"] for v in by_status.values()],
        "status_size_gb": [v["size_gb"] for v in by_status.values()],
        "codec_labels": [r["c"] for r in codec],
        "codec_savings_gb": [round(r["gb"], 2) for r in codec],
        "res_labels": [r["r"] for r in res],
        "res_savings_gb": [round(r["gb"], 2) for r in res],
    }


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

    def _missing_db_notice() -> str:
        return (f"no initialized state DB at "
                f"{app.config['DB_PATH']} yet. Create it from a "
                f"scan report: video-scan --dir <library> "
                f"--out-dir reports, then video-state import "
                f"--report reports/video_optimization_report.json "
                f"--db {app.config['DB_PATH']} — or point --db at "
                f"your existing state.db; --demo shows sample data.")

    @app.errorhandler(sqlite3.OperationalError)
    def _db_error(exc: Exception) -> tuple[str, int]:
        # Only a lock is "busy". Missing/empty DBs are handled in
        # the routes below; anything else shows its real message
        # instead of a refresh-forever busy page.
        if _db_error_kind(exc) == "busy":
            message = ("Database is busy (the converter holds the "
                       "write lock); wait a moment and refresh.")
        elif _db_error_kind(exc) == "missing":
            message = _missing_db_notice()
        else:
            message = f"Database error: {exc}"
        return render_template_string(
            ERROR_TEMPLATE, message=message,
            nav_html=_nav_html()), 503

    @app.get("/")
    def index() -> str:
        status = request.args.get("status", "")
        candidate = request.args.get("candidate", "")
        source_kind = request.args.get("source_kind", "")
        q = request.args.get("q", "")
        db_notice = ""
        try:
            conn = _connect(app.config["DB_PATH"])
            try:
                statuses = [r[0] for r in conn.execute(
                    "SELECT DISTINCT status FROM files ORDER BY status")]
                candidates = [r[0] for r in conn.execute(
                    "SELECT DISTINCT candidate FROM files "
                    "WHERE candidate IS NOT NULL ORDER BY candidate")]
                source_kinds = ([r[0] for r in conn.execute(
                    "SELECT DISTINCT source_kind FROM files "
                    "WHERE source_kind IS NOT NULL ORDER BY source_kind")]
                    if _has_column(conn, "source_kind") else [])
                s = _summary(conn)
                chart = _chart_data(conn, s) if s["total_files"] else {}
                rows = _queue(conn, status, candidate, q,
                              source_kind=source_kind)
            finally:
                conn.close()
        except sqlite3.OperationalError as exc:
            if _db_error_kind(exc) != "missing":
                raise
            statuses, candidates, source_kinds, rows = [], [], [], []
            chart = {}
            s = dict(_EMPTY_SUMMARY)
            db_notice = _missing_db_notice()
        summary_html = render_template_string(SUMMARY_TEMPLATE, s=s)
        return render_template_string(
            BASE_TEMPLATE, summary_html=summary_html, rows=rows, s=s,
            statuses=statuses, candidates=candidates,
            source_kinds=source_kinds,
            status=status, candidate=candidate,
            source_kind=source_kind, q=q,
            demo=app.config["DEMO"], db_notice=db_notice,
            nav_html=_nav_html("queue"),
            chart_json=json.dumps(chart))

    @app.get("/api/summary")
    def api_summary() -> object:
        try:
            conn = _connect(app.config["DB_PATH"])
            try:
                return jsonify(_summary(conn))
            finally:
                conn.close()
        except sqlite3.OperationalError as exc:
            if _db_error_kind(exc) != "missing":
                raise
            return jsonify(dict(_EMPTY_SUMMARY))

    @app.get("/api/summary-html")
    def api_summary_html() -> str:
        try:
            conn = _connect(app.config["DB_PATH"])
            try:
                s = _summary(conn)
            finally:
                conn.close()
        except sqlite3.OperationalError as exc:
            if _db_error_kind(exc) != "missing":
                raise
            s = dict(_EMPTY_SUMMARY)
        return render_template_string(SUMMARY_TEMPLATE, s=s)

    @app.get("/api/queue")
    def api_queue() -> object:
        try:
            conn = _connect(app.config["DB_PATH"])
            try:
                return jsonify(_queue(
                    conn, request.args.get("status", ""),
                    request.args.get("candidate", ""),
                    request.args.get("q", ""),
                    source_kind=request.args.get("source_kind", "")))
            finally:
                conn.close()
        except sqlite3.OperationalError as exc:
            if _db_error_kind(exc) != "missing":
                raise
            return jsonify([])

    @app.get("/file")
    def file_detail() -> str:
        path = request.args.get("path", "")
        try:
            conn = _connect(app.config["DB_PATH"])
        except sqlite3.OperationalError as exc:
            if _db_error_kind(exc) != "missing":
                raise
            return "No state DB yet — nothing to show.", 404
        try:
            row = conn.execute("SELECT * FROM files WHERE path = ?",
                               (path,)).fetchone()
            if row is None:
                return "File not in state DB", 404
            attempts = [dict(r) for r in conn.execute(
                "SELECT * FROM attempts WHERE path = ?"
                " ORDER BY id DESC LIMIT 50", (path,))]
            return render_template_string(DETAIL_TEMPLATE, row=dict(row),
                                          attempts=attempts,
                                          nav_html=_nav_html("queue"))
        finally:
            conn.close()

    def _runs_snapshot() -> list[dict]:
        with _RUNS_LOCK:
            return [dict(_RUNS[k]) for k in sorted(_RUNS, reverse=True)]

    def _history_html() -> tuple[str, str]:
        runs = _runs_snapshot()
        sig = hashlib.sha1(json.dumps(
            [[r["id"], r["status"], len(r["output"])] for r in runs]
        ).encode()).hexdigest()[:12]
        return (render_template_string(RUN_HISTORY_TEMPLATE,
                                       runs=runs, sig=sig), sig)

    @app.get("/runs")
    def runs_page() -> str:
        history_html, _sig = _history_html()
        return render_template_string(
            RUNS_TEMPLATE, runs=_runs_snapshot(),
            demo=app.config["DEMO"],
            error=request.args.get("error", ""),
            nav_html=_nav_html("runs"), history_html=history_html)

    @app.get("/api/runs-html")
    def runs_html():
        # HTMX poll: 204 (no swap) when nothing changed, so the
        # history updates live without a page reload and without
        # disturbing scroll/selection while idle.
        history_html, sig = _history_html()
        if request.args.get("sig") == sig:
            return "", 204
        return history_html

    def _run_post(builder) -> tuple[object, int]:
        """Shared POST handler: guards, allowlisted argv, start, redirect.

        *builder* takes (form, db_path) and returns (argv, error).
        A form POST redirects to /runs (the run shows there, with
        its output when it finishes); a JSON/API caller gets the
        run record as JSON instead, so both can use the endpoint.
        Errors follow the same split: JSON callers get the error
        object, a browser form comes back to /runs with the
        error as a banner instead of a raw JSON page.
        """
        from urllib.parse import quote as _quote

        from flask import redirect

        def _fail(message: str, status: int) -> tuple[object, int]:
            if request.accept_mimetypes.best == "application/json":
                return jsonify({"error": message}), status
            return redirect(f"/runs?error={_quote(message)}",
                            code=303), 303

        allowed, reason = _run_allowed(app)
        if not allowed:
            return _fail(reason, 403)
        argv, err = builder(_clean_form(request.form),
                            app.config["DB_PATH"])
        if err is not None:
            return _fail(err, 400)
        # kind is the module name, not the -m flag: argv is
        # [python, -m, video_optimizer.<module>, ...].
        kind = argv[2].split(".")[-1]
        meta = {}
        if kind == "padding_trim" and "--out-dir" in argv:
            meta["out_dir"] = argv[argv.index("--out-dir") + 1]
        record = _start_run(kind, argv, meta=meta)
        if request.accept_mimetypes.best == "application/json":
            return jsonify(record), 202
        return redirect("/runs#run-history", code=303), 303

    @app.post("/api/run/scan")
    def run_scan() -> tuple[object, int]:
        return _run_post(lambda form, _db: _build_scan_argv(form))

    @app.post("/api/run/convert-dry-run")
    def run_convert_dry_run() -> tuple[object, int]:
        return _run_post(_build_convert_dry_run_argv)

    @app.post("/api/run/stills")
    def run_stills() -> tuple[object, int]:
        return _run_post(lambda form, _db: _build_stills_argv(form))

    @app.post("/api/run/padding-preview")
    def run_padding_preview() -> tuple[object, int]:
        return _run_post(
            lambda form, _db: _build_padding_preview_argv(form))

    @app.post("/api/run/duplicates")
    def run_duplicates() -> tuple[object, int]:
        return _run_post(lambda form, _db: _build_duplicates_argv(form))

    @app.get("/api/runs")
    def api_runs() -> object:
        return jsonify(_runs_snapshot())

    @app.get("/api/runs/<run_id>")
    def api_run(run_id: str) -> tuple[object, int]:
        with _RUNS_LOCK:
            record = _RUNS.get(run_id)
        if record is None:
            return jsonify({"error": f"unknown run: {run_id}"}), 404
        return jsonify(dict(record)), 200

    def _padding_run(run_id: str) -> dict | None:
        with _RUNS_LOCK:
            record = _RUNS.get(run_id)
            record = dict(record) if record else None
        if record is None or record.get("kind") != "padding_trim":
            return None
        return record

    @app.get("/runs/<run_id>/review")
    def padding_review(run_id: str) -> tuple[object, int] | str:
        """Review a padding preview in the browser: proposal,
        stills, clip. Same guards as starting a run -- the
        preview files are library stills, so loopback-only and
        never in demo mode."""
        allowed, reason = _run_allowed(app)
        if not allowed:
            return jsonify({"error": reason}), 403
        record = _padding_run(run_id)
        if record is None:
            return jsonify({"error": f"unknown padding run: {run_id}"}), 404
        manifest = None
        proposal_md = None
        out_dir = Path(record.get("out_dir") or "")
        manifest_path = out_dir / "padding_preview_manifest.json"
        if manifest_path.is_file():
            try:
                manifest = json.loads(
                    manifest_path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                manifest = None
        proposal_path = out_dir / "proposal.md"
        if proposal_path.is_file():
            try:
                proposal_md = proposal_path.read_text(encoding="utf-8")
            except OSError:
                proposal_md = None
        return render_template_string(
            REVIEW_TEMPLATE, run=record, manifest=manifest,
            proposal_md=proposal_md, nav_html=_nav_html("padding"))

    @app.get("/runs/<run_id>/preview-file/<name>")
    def padding_preview_file(run_id: str, name: str):
        """Serve one preview artifact, allowlisted by name and
        confined to the run's own output directory."""
        allowed, reason = _run_allowed(app)
        if not allowed:
            return jsonify({"error": reason}), 403
        record = _padding_run(run_id)
        if record is None:
            return jsonify({"error": f"unknown padding run: {run_id}"}), 404
        if not re.fullmatch(
                r"still_[0-9]+_(keep|drop|check)_t[0-9]+s[.]jpg"
                r"|preview_clip[.]mkv|proposal[.]md"
                r"|padding_preview_manifest[.]json", name):
            return jsonify({"error": f"not a preview file: {name}"}), 404
        out_dir = Path(record.get("out_dir") or "").resolve()
        target = (out_dir / name).resolve()
        if target.parent != out_dir or not target.is_file():
            return jsonify({"error": f"not found: {name}"}), 404
        return send_file(target)

    return app


def main() -> int:
    ap = argparse.ArgumentParser(description="Video Optimizer Suite dashboard.")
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
              f"(the queue page will say so and show empty; "
              f"Safe runs at /runs work without it. Point --db "
              f"at your existing state.db for the real queue.)")
    app = create_app(db_path)
    app.run(host=args.host, port=args.port)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
