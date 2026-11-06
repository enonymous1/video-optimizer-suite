#!/usr/bin/env python3
"""Freeze the demo dashboard to static files for GitHub Pages.

GitHub Pages cannot run the live dashboard (Flask + SQLite +
htmx), but it can serve a frozen snapshot of it — and because
the snapshot is rendered here from the real templates and the
real demo data, it cannot drift into a hand-built mock. The
Pages workflow runs this on every push to main and deploys the
output directory.

    python -m video_optimizer.freeze --out-dir frozen

What is frozen (all rendered through Flask's test client, no
server is started, no real state.db is touched):

    index.html            the full queue (GET /)
    status-<status>.html  one page per demo status (GET /?status=...)
    file/<slug>.html      one detail page per demo row (GET /file?path=...)
    api/queue.json        GET /api/queue
    api/summary.json      GET /api/summary

What is rewritten, and why — a static host cannot do what the
live pages do, so the frozen pages say so instead of breaking
silently:

    * the filter <form> (a GET form) becomes links to the frozen
      status pages plus a "Static snapshot" note: search and the
      30 s live refresh need the local dashboard
      (``video-dashboard --demo``). The note carries the freeze
      date (day precision), so re-freezing the same day is
      byte-identical.
    * ``/file?path=...`` links become ``file/<slug>.html``;
      the JSON link becomes ``api/queue.json``; detail pages
      link back to ``../index.html``.
    * the htmx <script> and its hx-* attributes are removed:
      the summary is already server-rendered into the frozen
      HTML, and polling /api/summary-html would 404 on Pages.
    * the theme picker is KEPT: it is pure client-side
      (localStorage + CSS), so dark mode still works on Pages.

Any render that does not return 200 fails loudly (exit 1) —
in CI that makes the freeze a render smoke test as well as a
deploy step. The output directory is deleted and rebuilt on
every run, so stale pages never survive a UI change.
"""
from __future__ import annotations

import argparse
import json
import re
import shutil
import sys
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import unquote

from video_optimizer.dashboard import DEMO_ROWS, create_app, write_demo_db


def _slug(filename: str) -> str:
    """URL-safe slug from a demo filename, e.g. Sample Film (2021).mkv
    -> sample-film-2021 (the extension is dropped: it adds nothing
    to a frozen page name)."""
    stem = Path(filename).stem
    slug = re.sub(r"[^a-z0-9]+", "-", stem.lower()).strip("-")
    slug = re.sub(r"-+", "-", slug)
    return slug or "file"


def _static_nav(statuses: list[str], date: str) -> str:
    links = ['<a href="index.html">All statuses</a>'] + [
        f'<a href="status-{s}.html">{s}</a>' for s in statuses
    ]
    return (
        "<p><b>Static snapshot</b> — generated "
        f"{date} from the demo dashboard. Search and live refresh "
        "need the local dashboard (<code>video-dashboard --demo</code>); "
        "the links below open the frozen pages for each status.<br>"
        + " · ".join(links)
        + "</p>"
    )


def freeze(out_dir: Path) -> list[Path]:
    """Render the demo dashboard to static files under *out_dir*.

    The directory is deleted first and rebuilt from scratch.
    Returns the list of files written, in write order.
    """
    out_dir = Path(out_dir)
    statuses = sorted({row[2] for row in DEMO_ROWS})
    slugs = {row[0]: _slug(row[1]) for row in DEMO_ROWS}
    date = datetime.now(timezone.utc).strftime("%Y-%m-%d")

    with tempfile.TemporaryDirectory(prefix="hevc-freeze-") as td:
        app = create_app(write_demo_db(Path(td) / "demo.db"), demo=True)
        app.testing = True
        client = app.test_client()

        def get(url: str, **kw: str) -> str:
            resp = client.get(url, query_string=kw or None)
            if resp.status_code != 200:
                raise RuntimeError(f"freeze: GET {url} -> {resp.status_code}")
            return resp.get_data(as_text=True)

        def rewrite_index(html: str) -> str:
            # htmx cannot run statically: drop the script and the
            # polling attributes (the summary is already rendered).
            html = html.replace(
                '<script src="https://unpkg.com/htmx.org@1.9.12"></script>\n',
                "")
            html = html.replace(
                ' hx-get="/api/summary-html" hx-trigger="every 30s"'
                ' hx-swap="innerHTML"',
                "")
            # The filter form cannot submit anywhere useful on a
            # static host; replace it with links + the snapshot note.
            html = re.sub(
                r"<form method=\"get\">.*?</form>",
                _static_nav(statuses, date),
                html, count=1, flags=re.DOTALL)
            # Detail links and the JSON link become frozen files.
            html = re.sub(
                r'href="/file\?path=([^"]+)"',
                lambda m: f'href="file/{slugs[unquote(m.group(1))]}.html"',
                html)
            html = re.sub(r'href="/api/queue[^"]*"',
                          'href="api/queue.json"', html)
            return html

        def rewrite_detail(html: str) -> str:
            # The detail page's only server link is "← Queue".
            return html.replace('href="/"', 'href="../index.html"')

        if out_dir.exists():
            shutil.rmtree(out_dir)
        (out_dir / "file").mkdir(parents=True)
        (out_dir / "api").mkdir(parents=True)
        written: list[Path] = []

        def write(rel: str, text: str) -> None:
            path = out_dir / rel
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text, encoding="utf-8")
            written.append(path)

        write("index.html", rewrite_index(get("/")))
        for status in statuses:
            write(f"status-{status}.html",
                  rewrite_index(get("/", status=status)))
        for path, _filename in ((r[0], r[1]) for r in DEMO_ROWS):
            write(f"file/{slugs[path]}.html",
                  rewrite_detail(get("/file", path=path)))
        write("api/queue.json", get("/api/queue"))
        write("api/summary.json", get("/api/summary"))
        return written


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(
        description="Freeze the demo dashboard to static files.")
    ap.add_argument("--out-dir", type=Path, default=Path("frozen"),
                    help="directory to (re)build (default: frozen)")
    args = ap.parse_args(argv)
    try:
        written = freeze(args.out_dir)
    except RuntimeError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1
    print(f"Froze {len(written)} file(s) into {args.out_dir}/:")
    for path in written:
        print(f"  {path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
