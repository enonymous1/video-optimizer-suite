#!/usr/bin/env python3
"""Dashboard tests: escaping, queue counts, LIKE wildcards.

    python tests/test_dashboard.py

Skips (exit 0) when Flask is not installed — the dashboard is the
only Flask-dependent part of the suite, and CI does not install
requirements on every runner. When Flask is present, uses its test
client against a synthetic state DB; no server is started and no
real media is needed.

Covers the defects fixed in the 2026-10-31 staff review:
  * string templates (render_template_string) have no filename, so
    Flask's extension-based autoescape left them unescaped: a
    filename or ?q= value containing HTML rendered live. Fixed by
    forcing app.jinja_env.autoescape = True in create_app().
  * the queue page printed "N file(s)" from the capped LIMIT 500
    query while the summary counted all files, so the two numbers
    disagreed on libraries over 500 files. The page now prints
    "Showing X of N".
  * a ?q= value of "%" matched every row, because LIKE wildcards
    were not escaped. _queue() now escapes \\, %, and _.
"""
from __future__ import annotations

import sqlite3
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import os
_ROOT = Path(__file__).resolve().parent.parent
os.environ["PYTHONPATH"] = (str(_ROOT) + os.pathsep
                              + os.environ.get("PYTHONPATH", ""))

try:
    import flask  # noqa: F401
except ImportError:
    print("SKIP: Flask not installed (dashboard tests need it).")
    raise SystemExit(0)

from video_optimizer.dashboard import DEMO_ROWS, create_app, write_demo_db  # noqa: E402


def main() -> int:
    failures: list[str] = []

    def check(name: str, cond: bool, detail: str = "") -> None:
        print(("PASS " if cond else "FAIL ") + name + (f" -- {detail}" if detail and not cond else ""))
        if not cond:
            failures.append(name)

    with tempfile.TemporaryDirectory() as td:
        db = Path(td) / "state.db"
        conn = sqlite3.connect(str(db))
        conn.execute("CREATE TABLE files (path TEXT, filename TEXT, status TEXT,"
                     " candidate TEXT, source_kind TEXT, size_gb REAL,"
                     " video_codec TEXT, resolution TEXT,"
                     " estimated_savings_gb REAL, actual_savings_gb REAL)")
        conn.execute("CREATE TABLE attempts (id INTEGER PRIMARY KEY, path TEXT,"
                     " finished_at TEXT, status TEXT, detail TEXT)")
        evil = '"><svg onload=alert(1)>.mkv'
        conn.execute("INSERT INTO files VALUES (?,?,?,?,?,?,?,?,?,?)",
                     (f"/media/{evil}", evil, "pending", "High Priority",
                      "flat", 1.0, "H.264", "1920x1080", 0.5, None))
        conn.execute("INSERT INTO files VALUES (?,?,?,?,?,?,?,?,?,?)",
                     ("/media/plain.mkv", "plain.mkv", "converted",
                      "Medium", "flat", 2.0, "HEVC", "1920x1080", 1.0, 1.0))
        conn.execute("INSERT INTO attempts VALUES (1,?,?,?,?)",
                     (f"/media/{evil}", "2026-01-01", "failed",
                      "<script>alert(2)</script>"))
        conn.commit()
        conn.close()

        app = create_app(db)
        app.testing = True
        client = app.test_client()

        body = client.get("/", query_string={"q": '"><svg onload=alert(9)>'}
                          ).get_data(as_text=True)
        check("reflected ?q= payload is escaped, not live HTML",
              "<svg onload" not in body and "&lt;svg" in body)
        check("queue count shows shown-of-total",
              "Showing 0 of 2" in body)
        body = client.get("/", query_string={"q": "svg"}
                          ).get_data(as_text=True)
        check("matching filter shows 1 of 2",
              "Showing 1 of 2" in body)
        body = client.get("/", query_string={"q": "%"}
                          ).get_data(as_text=True)
        check("LIKE wildcard % does not match every row",
              "Showing 0 of 2" in body)
        detail = client.get("/file", query_string={"path": f"/media/{evil}"}
                            ).get_data(as_text=True)
        check("attempt detail HTML is escaped",
              "<script>alert(2)</script>" not in detail
              and "&lt;script&gt;" in detail)
        check("unknown file is 404, not a crash",
              client.get("/file", query_string={"path": "/nope.mkv"}
                         ).status_code == 404)

    with tempfile.TemporaryDirectory() as td:
        demo_db = write_demo_db(Path(td) / "demo.db")
        demo_app = create_app(demo_db, demo=True)
        demo_app.testing = True
        client = demo_app.test_client()
        body = client.get("/").get_data(as_text=True)
        check("demo page shows the Demo mode banner",
              "Demo mode" in body and "not your library" in body)
        body = client.get("/").get_data(as_text=True)
        check("queue charts + vendored assets, no CDN",
              'id="chart-data"' in body
              and 'src="/static/chart.umd.min.js"' in body
              and 'src="/static/htmx.min.js"' in body
              and "unpkg.com" not in body)
        runs = client.get("/runs").get_data(as_text=True)
        check("queue and runs share one content width",
              "max-width:1100px" in body and "max-width:1100px" in runs
              and "max-width:900px" not in runs)
        check("wordmark same size on queue and runs",
              body.count("font-size:1.5rem") == 1
              and runs.count("font-size:1.5rem") == 1
              and "<h1>Queue</h1>" in body)
        check("vendored assets are served",
              client.get("/static/htmx.min.js").status_code == 200
              and client.get(
                  "/static/chart.umd.min.js").status_code == 200)
        check("demo page shows all sample rows",
              f"Showing {len(DEMO_ROWS)} of {len(DEMO_ROWS)}" in body
              and "Sample Film (2021).mkv" in body)
        check("demo status filter works on sample rows",
              client.get("/api/queue", query_string={"status": "pending"}
                         ).get_json().__len__() == 2)
        check("demo detail page serves a sample file",
              client.get("/file", query_string={
                  "path": "/demo/library/Sample Film (2019).mkv"}
              ).status_code == 200)
        plain_app = create_app(demo_db)
        plain_app.testing = True
        check("non-demo page has no Demo mode banner",
              "Demo mode" not in
              plain_app.test_client().get("/").get_data(as_text=True))
        # Theme: AdminLTE-style menu (v2.9.5) -- icon button,
        # Light/Dark/Auto options, checkmark on the active mode,
        # Auto default following the OS.
        check("queue page has Light/Dark/Auto theme menu",
              'id="theme-picker"' in body
              and all(f'data-theme-option="{v}"' in body
                      for v in ("light", "dark", "auto"))
              and 'data-theme-option="auto"' in body
              and "theme-check" in body
              and "<svg" in body)
        check("theme CSS follows OS by default, stored choice wins",
              "prefers-color-scheme" in body
              and '[data-theme="dark"]' in body
              and "color-scheme" in body)
        check("theme preference is read from localStorage pre-paint",
              "hevc-theme" in body
              and "document.documentElement.setAttribute('data-theme'"
              in body)
        check("detail page has the theme picker too",
              'id="theme-picker"' in
              client.get("/file", query_string={
                  "path": "/demo/library/Sample Film (2019).mkv"}
              ).get_data(as_text=True))
        check("no template placeholder text leaks into the page",
              "THEME_PICKER_HTML" not in body
              and "THEME_PICKER_SCRIPT" not in body)

    # Missing/empty DB (fresh extract, --db state.db with no
    # state.db yet): landing page explains, never claims "busy",
    # creates no empty DB file, and Safe runs still work.
    with tempfile.TemporaryDirectory() as td:
        missing = Path(td) / "state.db"
        app = create_app(missing)
        app.testing = True
        client = app.test_client()
        resp = client.get("/")
        body = resp.get_data(as_text=True)
        check("missing DB landing page explains, not busy",
              resp.status_code == 200
              and "No state DB yet" in body
              and "Database is busy" not in body
              and "Safe runs" in body, f"{resp.status_code}")
        check("landing page is Video Optimizer Suite with top nav",
              "Video Optimizer Suite" in body
              and "HEVC Pipeline Queue" not in body
              and 'class="top-nav"' in body
              and 'href="/runs#run-padding-preview"' in body)
        check("DB banner gives the create steps",
              "video-state import" in body
              and "video_optimization_report.json" in body)
        check("smart stills card sets count/size expectations",
              "12 stills" in body and "MB" in body)
        check("missing DB is not created by viewing the dashboard",
              not missing.exists())
        check("missing DB api queue/summary are empty, not 503",
              client.get("/api/queue").get_json() == []
              and client.get("/api/summary").get_json()["total_files"] == 0)
        check("missing DB still serves Safe runs",
              client.get("/runs").status_code == 200)
        empty = Path(td) / "empty.db"
        empty.touch()
        eclient = create_app(empty).test_client()
        check("empty DB file landing page explains, not busy",
              "No state DB yet" in eclient.get("/").get_data(as_text=True))
        from video_optimizer.dashboard import _db_error_kind
        check("db error kinds: locked=busy, no table=missing",
              _db_error_kind(Exception("database is locked")) == "busy"
              and _db_error_kind(Exception("no such table: files"))
              == "missing"
              and _db_error_kind(Exception("disk I/O error")) == "other")

    print(f"\n{len(failures)} failure(s)" if failures else "\nAll dashboard checks passed.")
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
