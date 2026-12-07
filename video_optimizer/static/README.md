# Vendored front-end assets

Downloaded once and shipped with the package so the local
dashboard (and the frozen Pages demo) work fully offline —
no CDN dependency at runtime.

- `htmx.min.js` — HTMX 1.9.12, from
  https://unpkg.com/htmx.org@1.9.12/dist/htmx.min.js
  License: Zero-Clause BSD (bigskysoftware/htmx).
- `chart.umd.min.js` — Chart.js 4.4.7, from
  https://cdn.jsdelivr.net/npm/chart.js@4.4.7/dist/chart.umd.min.js
  License: MIT (Chart.js Contributors).

To update: download the new pinned version over the file,
bump the version here, and re-run the dashboard/freeze tests.
