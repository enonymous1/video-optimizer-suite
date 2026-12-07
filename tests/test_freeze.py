#!/usr/bin/env python3
"""Freeze tests: the demo dashboard renders to honest static files.

    python tests/test_freeze.py

Skips (exit 0) when Flask is not installed — same rule as the
dashboard suite. Runs video_optimizer.freeze.freeze() into a temp
dir and checks the frozen output: every expected file exists, the
queue page keeps its demo rows and theme picker, nothing links
back to a live route (no /file?path=, /api/queue?, <form>, or
hx-* polling — all of those would 404 on Pages), and the JSON
files parse with the right row counts.
"""
from __future__ import annotations

import json
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

try:
    import flask  # noqa: F401
except ImportError:
    print("SKIP: Flask not installed (freeze renders through it).")
    raise SystemExit(0)

from video_optimizer.dashboard import DEMO_ROWS  # noqa: E402
from video_optimizer.freeze import _slug, freeze  # noqa: E402


def main() -> int:
    failures: list[str] = []

    def check(name: str, cond: bool, detail: str = "") -> None:
        print(("PASS " if cond else "FAIL ") + name + (f" -- {detail}" if detail and not cond else ""))
        if not cond:
            failures.append(name)

    with tempfile.TemporaryDirectory() as td:
        out = Path(td) / "frozen"
        first = freeze(out)
        statuses = sorted({row[2] for row in DEMO_ROWS})
        expected = (
            ["index.html"]
            + [f"status-{s}.html" for s in statuses]
            + [f"file/{_slug(r[1])}.html" for r in DEMO_ROWS]
            + ["runs.html", "api/queue.json", "api/summary.json",
               "assets/htmx.min.js", "assets/chart.umd.min.js"]
        )
        check("freeze writes every expected file",
              sorted(p.name for p in first) == sorted(Path(e).name for e in expected)
              and all((out / e).is_file() for e in expected),
              f"got {[str(p) for p in first]}")

        index = (out / "index.html").read_text(encoding="utf-8")
        check("frozen queue keeps the demo rows",
              "Showing 6 of 6" in index
              and "Sample Film (2021).mkv" in index)
        check("frozen queue keeps the theme picker (it works statically)",
              'id="theme-picker"' in index
              and "prefers-color-scheme" in index)
        check("frozen queue says it is a static snapshot",
              "Static snapshot" in index and "video-dashboard --demo" in index)
        check("frozen queue has no live-route links left",
              "/file?path=" not in index and "/api/queue?" not in index
              and "<form" not in index)
        check("frozen queue has no htmx polling left",
              "hx-get" not in index and "htmx.org" not in index)
        check("frozen queue charts use vendored local assets",
              'src="assets/chart.umd.min.js"' in index
              and 'id="chart-data"' in index
              and "/static/" not in index)
        check("frozen queue links to frozen detail + JSON files",
              'href="file/sample-film-2021.html"' in index
              and 'href="api/queue.json"' in index)
        check("frozen queue links to the frozen status pages",
              all(f'href="status-{s}.html"' in index for s in statuses))
        check("frozen queue shows the feature cards",
              "video-scan --file" in index and "--files-from" in index
              and "video-stills --smart" in index and "--dedup" in index
              and "--padding-check" in index
              and "video-padding-trim" in index)
        check("frozen queue links the runs card to runs.html",
              'href="runs.html"' in index and 'href="/runs"' not in index)

        runs = (out / "runs.html").read_text(encoding="utf-8")
        check("frozen runs page keeps the run headings",
              "Safe runs" in runs and "Scan" in runs and "Stills" in runs
              and "Convert preview" in runs
              and "Padding preview" in runs)
        check("frozen runs page has no live run forms left",
              "<form" not in runs and "/api/run" not in runs)
        check("frozen runs page says runs need the local dashboard",
              "needs the local dashboard" in runs
              and "loopback-only" in runs)
        check("frozen runs page links back to the frozen queue",
              'href="index.html"' in runs and 'href="/"' not in runs)

        pending = (out / "status-pending.html").read_text(encoding="utf-8")
        check("frozen pending page shows only the pending rows",
              "Showing 2 of 6" in pending
              and "Sample Film (2021).mkv" in pending
              and "Sample Film (2019).mkv" not in pending)

        detail = (out / "file" / "sample-film-2019.html").read_text(encoding="utf-8")
        check("frozen detail page serves its row and links back",
              "Sample Film (2019).mkv" in detail
              and 'href="../index.html"' in detail
              and 'id="theme-picker"' in detail)

        queue = json.loads((out / "api" / "queue.json").read_text(encoding="utf-8"))
        summary = json.loads((out / "api" / "summary.json").read_text(encoding="utf-8"))
        check("frozen queue JSON has all demo rows",
              isinstance(queue, list) and len(queue) == len(DEMO_ROWS))
        check("frozen summary JSON matches the demo rows",
              summary["total_files"] == len(DEMO_ROWS))

        # Re-freezing rebuilds the directory from scratch and is
        # byte-identical within the same day (date-only stamp).
        second = freeze(out)
        check("re-freeze rebuilds byte-identical output",
              [p.read_bytes() for p in first] == [p.read_bytes() for p in second])

    print(f"\n{len(failures)} failure(s)" if failures else "\nAll freeze checks passed.")
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
