# Changelog

## v2.13.3 — 2026-12-11: cover-art encode fix

- `crf-test` and `hevc-convert` failed instantly
  ("Invalid argument") on files with embedded cover art:
  cover.jpg is a second video stream (mjpeg) and the old
  `-map 0` applied libx265 to it too. Encodes now map
  `0:v:0` / `0:a?` / `0:s?` / `0:t?` explicitly — cover
  art dropped, ASS font attachments kept. Found on
  Jujutsu Kaisen (EMBER/TTGA release); regression test
  with synthetic cover art + font attachment.

## v2.13.2 — 2026-12-10: ingest-check --no-dupes

- `--no-dupes` skips duplicate checking entirely
  (staging-internal and library); scan, naming, and
  audio review still run. Omitting `--library` alone
  still checks duplicates within staging.

## v2.13.1 — 2026-12-10: ingest-check show matching

- Duplicate candidates were matched by episode id alone,
  so a Season 02 batch matched 865 library files (every
  show's S02Exx). Candidates now must also share the
  show-name words from the filename (scene and canonical
  names normalize to the same key).

## v2.13.0 — 2026-12-10: audio-track review in ingest-check

- `video-ingest-check` now classifies every audio track
  KEEP / REMOVE / REVIEW with a reason: known non-English
  and duplicate English mixes are removal candidates,
  commentary/descriptive tracks are content and kept,
  untagged tracks are review-never-remove, lossless is
  review (keep if the playback chain uses it), and a
  non-English/commentary default track is flagged.
  Per-track table in the report; >=100 MB removable
  audio promotes OK to REVIEW.

## v2.12.0 — 2026-12-10: video-ingest-check

- New `video-ingest-check --dir <staging> --library <root>`
  (repeatable) vets new files before they join the library:
  probe scan with cropdetect, duplicate check against
  same-episode library files (filename-matched first, so
  the whole library is never probed), canonical-naming
  check. Per-file BLOCK / REVIEW / OK verdicts in
  `ingest_report.md/.json`; exit 1 on any BLOCK.
  Read-only.

## v2.11.3 — 2026-12-09: dupes survives locked files

- A same-size file that cannot be opened for hashing
  (PermissionError, e.g. held by Plex) crashed the whole
  duplicate check. It now warns, skips exact-hash for
  that file, and still fingerprint-matches it.

## v2.11.2 — 2026-12-09: subtitle total packet fallback

- English-only subtitle tracks with no size/bitrate left
  Subtitle_Est_MB unknown (22 files in Justin's American
  Dad re-scan); the packet-size fallback now covers that
  case too, not just removable-track savings.

## v2.11.1 — 2026-12-09: one wordmark size

- The suite name was a large H1 on Queue/error pages and
  small bold text on Safe runs/detail/review, so it changed
  size between tabs. One shared 1.5rem wordmark everywhere;
  Queue gained its own H1 like Safe runs.

## v2.11.0 — 2026-12-09: track-savings columns

- Scan report gains `NonEnglish_Audio_Tracks`,
  `NonEnglish_Audio_Savings_MB`,
  `NonEnglish_Subtitle_Savings_MB`, and `Subtitle_Est_MB`
  (all embedded subtitles — the sidecar question), with
  summary totals. Only known non-English tracks count as
  removable; untagged/undetermined never do. Sizes from
  NUMBER_OF_BYTES tag, else bit_rate x duration, else a
  packet-size sum (demux only) when a removable track is
  otherwise unmeasurable; still unknown rather than guessed
  when none of those work.

## v2.10.2 — 2026-12-09: one content width

- Queue was 1100px while Safe runs/detail/review/error were
  900px, so navigating visibly changed the margins. All
  pages now share the queue's 1100px content width.

## v2.10.1 — 2026-12-08: dupes keep-pick codec rank

- Keep recommendation now ranks codec efficiency above raw
  bitrate, so an HEVC copy beats the larger H.264 copy it
  replaced (found in Justin's American Dad S15 duplicates
  before he ran the checker).

## v2.10.0 — 2026-12-08: duplicate checker (video-dupes)

- New `video-dupes --dir <show>` (or `--report <scan.json>`):
  finds the same episode under different names/encodes via
  exact SHA-256 copies and sampled frame fingerprints (8x8
  average hash at five points; re-encodes match, different
  episodes of the same show do not, despite near-identical
  durations). Same-SxxEyy files whose content differs are
  flagged as episode conflicts (mislabel/different cut), not
  grouped as duplicates.
- Report (`duplicates_report.md` + `.json`): groups with a
  keep recommendation (resolution, bitrate, audio channels,
  subtitles) and reclaimable size. Deletes nothing, ever.
- Safe runs gained a Duplicates tab/form.

## v2.9.9 — 2026-12-08: scanner ffprobe error points at video-doctor

- `video-scan` with ffprobe off PATH now leads with
  `video-doctor --fix-path` (the installed-but-off-PATH WinGet
  case) before the install commands, matching
  `video-padding-trim`. The old hint sent people to reinstall
  an ffmpeg they already had.

## v2.9.8 — 2026-12-07: queue charts, live run polling, vendored assets

Incremental front-end upgrade (Alpine/Pico evaluated and
skipped: HTMX already covers the interactivity, Pico would
fight the theme system).

- **Chart.js queue charts:** files by status (doughnut),
  estimated savings by codec, library size by status, and
  estimated savings by resolution. Theme-aware (colors from
  the CSS variables, redrawn on theme/OS change), hidden
  when there is no DB yet, and baked into the frozen demo.
- **HTMX live run history:** `/runs` polls `/api/runs-html`
  every 3s and swaps only the history fragment — no more
  full-page reload while a run streams. Unchanged polls get
  a 204 no-swap, so scroll/selection are undisturbed.
- **Vendored assets, no CDN:** HTMX 1.9.12 and Chart.js
  4.4.7 ship in `video_optimizer/static/` (versions/licenses
  in its README) and are served locally; the frozen demo
  copies them to `assets/`. The dashboard now works fully
  offline.
- **Navigation de-stacked:** the "← Queue" / "← Safe runs"
  back-links duplicated the new top nav; replaced with the
  Video Optimizer Suite wordmark, and the Safe runs command
  nav is now underline tabs, visually distinct from the
  top-nav pills.

## v2.9.7 — 2026-12-07: Video Optimizer Suite name, top nav, card grid

- The dashboard is **Video Optimizer Suite** everywhere (page
  titles and headings), replacing "HEVC Pipeline Queue" /
  "HEVC Pipeline" — HEVC is one thing it does, not the name.
- Top navigation on every page (Queue / Safe runs / Padding
  preview pills, current page highlighted), matching the
  Safe runs command nav. Frozen demo rewrites the links to
  the static files.
- Queue feature cards are an even two-column grid (one column
  narrow) with consistent spacing into the summary cards,
  instead of content-sized cards ragged against them.
- Smart stills card sets expectations: up to 12 stills per
  file by default regardless of duration, full-resolution
  JPGs roughly 0.3–1.1 MB each at 1080p (up to ~13 MB per
  movie), 4K several MB each, `--width`/`--quality` to shrink.
- The no-state-DB banner now gives the exact create steps
  (scan, then `video-state import`).

## v2.9.6 — 2026-12-07: pasted quoted paths + form error banner

- Dashboard path fields accept a path pasted with its CLI
  quotes (`"H:\...\Stargate (1994).mp4"`): surrounding
  quotes/whitespace are stripped from every path field and
  each line of the file-list fields before validation. The
  quoted string is not a file that exists, so the form
  previously answered `not found: "\"H:\\...\""`.
- Browser form errors return to `/runs` with a "Run not
  started: ..." banner instead of landing on a raw JSON
  error page. JSON/API callers still get the error object
  with the same status codes (400/403).

## v2.9.5 — 2026-12-07: Safe runs organization + AdminLTE theme menu

- **Safe runs is no longer one long list:** sticky command
  nav pills (Scan / Convert preview / Stills / Padding
  preview / Run history) act as tabs — one form at a time,
  hash deep-links (`#run-padding-preview` from the queue
  card, `#run-history` after submitting) land on the right
  place, and without JS every form still shows stacked with
  the pills as plain anchors. Forms lay out two-column on
  wide screens (textareas/checkboxes full width), each
  command gets a one-line description, and run output
  blocks cap their height with scrolling.
- **Theme control matches the AdminLTE standard:** icon
  button (sun / moon / half-circle) opening a Light / Dark /
  Auto dropdown with a checkmark on the active mode. Auto
  is the default and follows the OS; the stored value is
  the mode, so Auto keeps following later OS changes.
  Applies to every dashboard page (queue, detail, runs,
  review, error) since they share the picker.
- Freeze form-stripping updated for the classed run forms;
  frozen `runs.html` keeps nav, headings, and descriptions
  with no live forms.
- Tests: dashboard 22, dashboard-run 35 (nav pills/tabs,
  history redirect), freeze 19; twelve suites pass. Tab +
  theme menu also verified live in headless Chromium
  (switching, checkmark, stored mode, light apply).

## v2.9.4 — 2026-12-07: dashboard landing page without a state DB

- Fixed the fresh-extract landing page: with no `state.db`
  yet, `/` said "Database is busy (the converter holds the
  write lock); wait a moment and refresh" forever. Cause:
  sqlite silently created an empty DB file, every query
  failed with "no such table", and the error handler labelled
  every OperationalError as busy.
- The dashboard now connects read-only (`mode=ro`, so viewing
  never creates an empty DB), classifies DB errors
  (locked = busy, no-table/unable-to-open = missing, other =
  shown as-is), and renders the queue page with a "No state
  DB yet" banner + empty queue instead of an error. Safe
  runs work without the DB and the banner links there.
  `/api/queue` / `/api/summary` return empty structures;
  a genuinely locked DB gets a themed 503 page with Queue /
  Safe runs links instead of bare text.
- Startup NOTE for a missing DB now says what actually
  happens and how to point `--db` at the real file.
- Tests: dashboard suite 22 checks (missing DB landing,
  no file created, empty APIs, Safe runs served, empty-file
  DB, error classification). Twelve suites pass.

## v2.9.3 — 2026-12-07: trigger + review padding preview in the dashboard

- **Review page:** each padding-preview run in the Safe runs
  history links to `/runs/<id>/review` — proposal (cut, basis,
  warnings, exact trim + go-ahead commands), keep/drop stills
  grid, preview clip player, and `proposal.md`, all in the
  browser instead of digging through the output folder.
  Preview files are served only under the same guards as
  starting a run (loopback-only, never demo), allowlisted by
  filename, and confined to that run's own output directory.
- **Live run output:** dashboard runs stream output into the
  run record line by line, and `/runs` (and the review page)
  auto-refresh while the latest run is running — a padding
  decode shows its percent progress in the front end too.
- **Trigger refinements:** the Padding preview form gains a
  manual cut point (seconds or H:MM:SS, validated) for
  re-previewing after review, and a regenerate checkbox
  (preview-files-only overwrite; `--apply-trim` remains
  forbidden, so a click still can never write the trimmed
  file). Preview-window validation now accepts exactly 5s,
  matching the CLI.
- Applying the trim stays CLI-only by design; the review page
  shows the exact go-ahead command to run.
- Tests: dashboard-run suite 34 checks (review page, still
  serving, allowlist/LAN/demo refusals, cut-at + regenerate,
  flag-like cut-at 400, live streaming). Twelve suites pass;
  frozen demo keeps the feature card with its runs link
  rewritten to `runs.html`.

## v2.9.2 — 2026-12-07: padding progress + stream-mismatch proposal

- **Live progress:** the padding decode is a whole-file pass
  that takes minutes on a feature film and previously printed
  nothing until it finished — indistinguishable from a hang.
  `detect_padding` now accepts a progress callback fed from
  ffmpeg's stats lines, `video-padding-trim` prints the stage
  plus a percent/elapsed line as it decodes (and stage lines
  for preview/apply), and `video-scan --padding-check` prints
  a heads-up that each file is decoded in full.
- **Stream-duration mismatch proposes a trim** (the real
  Stargate shape, found live 2026-12-07): container 7:13:45,
  trailing black 0.0s, trailing silence 18245.6s, last content
  7779.5s (2:09:39) — the video stream ends there and the
  silent audio track runs ~5h past it, so no black picture
  exists to form a black+silent overlap and v2.9.0 proposed
  nothing. Now, when one stream ends well before the
  container while the other is silent/black across the whole
  excess, the cut is proposed at the shorter stream's end
  (+ `--keep-seconds` tail) with the basis stated. If the
  longer stream has real content in the excess, still no
  proposal. Manifest/proposal record per-stream durations
  when they differ from the container.
- Preview stills clamp to the video stream's own duration
  (stills past the picture's end failed with ffmpeg EOF
  errors); preview failure messages are single-line last
  errors instead of truncated stderr tails; the
  silence/black-starts-earlier warnings only fire when a cut
  is actually proposed.
- Tests: padding-check suite 24 checks (stats-time parse,
  progress callback), padding-trim suite 29 checks (mismatch
  both directions, content-in-excess refusal, synthetic
  mismatch file end to end, stage/progress output). Twelve
  suites, all pass.

## v2.9.1 — 2026-12-07: prerequisite doctor (video-doctor)

- New `video-doctor` (`video_optimizer/doctor.py`): checks
  Python 3.10+, ffmpeg/ffprobe on PATH (with versions),
  `libx265` (required for CPU encodes — an LGPL build fails
  with the fix), NVENC/QSV encoders and the
  blackdetect/silencedetect padding filters (warnings), and
  optional Flask/tqdm/exiftool (warnings). Every failure prints
  the exact fix; exit 1 when a required prerequisite is
  missing, 0 otherwise.
- The case that prompted it: WinGet had installed
  BtbN.FFmpeg.GPL, so `winget install` said "already installed,
  no upgrade", yet `where.exe ffmpeg` found nothing — the
  binaries were under
  `%LOCALAPPDATA%\Microsoft\WinGet\Packages\...` and their
  folder never reached PATH. On Windows the doctor searches
  that tree, names the real install folder, and
  `video-doctor --fix-path` adds it to the user PATH
  (registry, idempotent, value type preserved). PATH is never
  modified without the flag; a reopened terminal is required
  before other tools see it.
- `video-padding-trim`'s ffmpeg-missing error now points at
  `video-doctor` instead of dead-ending.
- README: Prerequisites and Troubleshooting cover the doctor
  and the WinGet PATH trap. New `tests/test_doctor.py`
  (16 checks, all probes faked); padding-trim suite now
  23 checks. CI runs twelve suites.

## v2.9.0 — 2026-12-07: padding preview + proposed trim

- New `video-padding-trim` (`video_optimizer/padding_trim.py`):
  the preview/proposed-fix companion to `--padding-check`.
  Default run re-checks the one file, proposes a cut **only**
  from the black-AND-silent overlap to EOF (keeping
  `--keep-seconds 2` of tail; black-only credits and
  silence-only end cards propose nothing, with the reason
  stated), and writes preview stills either side of the cut
  (keep/drop), a stream-copied `preview_clip.mkv` spanning it,
  `proposal.md` (exact trim command + exact go-ahead command),
  and `padding_preview_manifest.json` into `--out-dir`.
  Nothing is trimmed. `--dry-run` writes nothing at all.
  `--cut-at <seconds|1:30|0:01:30>` overrides the detected cut.
- `--apply-trim` is the explicit go-ahead, CLI-only: writes a
  **new** file (`<stem>.trimmed<ext>` in `--out-dir`, or
  `--trim-out`) by stream copy (`-map 0 -c copy`, no
  re-encode), refuses an existing output without
  `--overwrite`, refuses `--trim-out` equal to the input even
  with `--overwrite`, and verifies the result's
  duration/streams (warning if stream-copy packet boundaries
  run >15s past the cut). The original is never modified;
  replacing it stays a separate manual step.
- Dashboard: Safe runs gains a **Padding preview** form
  (`/api/run/padding-preview`, preview only — `--apply-trim`
  joins the forbidden dashboard tokens, so a click can never
  write the trimmed file); queue feature card updated (kept in
  the frozen demo).
- New `tests/test_padding_trim.py` (22 checks): proposal logic
  (overlap / black-only / silence-only / credits-audio-kept /
  manual cut), preview stills+clip with nothing trimmed,
  dry-run writes nothing, apply writes+verifies a new file,
  existing-output and input-as-output refusals. Dashboard-run
  suite now 23 checks. CI runs eleven suites.

## v2.8.0 — 2026-12-06: trailing padding check (black + silence runs)

- `video-scan --padding-check` finds long black and/or silent
  runs, especially extra time after the credits (the Stargate
  (1994) case): one whole-file decode pass, downscaled to 320px,
  with ffmpeg `blackdetect` + `silencedetect` together. New
  columns: `Trailing_Black_Seconds`, `Trailing_Silence_Seconds`,
  `Trailing_Black_Silence_Seconds` (black AND silent to EOF),
  `Longest_Black_Seconds` / `Longest_Silence_Seconds` with start
  times, and `Last_Content_Seconds` (where the trailing run
  begins). Runs are detected from 5s
  (`--padding-detect-seconds`), flagged from 30s
  (`--padding-min-seconds`), silence floor −50dB (`--silence-db`);
  the knobs error without `--padding-check` instead of being
  silently ignored. Only the first video/audio stream is checked.
  Without the flag the columns stay unknown, not zero; a failed
  decode also leaves them unknown. Check only — nothing is
  trimmed.
- `Bloat_Flags` tokens: `trailing-padding:<len>` for the overlap
  (the strong signal — credits carry music/text, so black alone
  is weaker), else `trailing-black:` / `trailing-silence:`, plus
  `long-black-run:<len>@<start>` / `long-silence-run:` for a
  longest run that is not already the trailing run. The summary
  report gains a "Trailing padding / long black & silence runs"
  section listing flagged files with duration, trailing run, and
  last-content time.
- Dashboard: the Safe runs scan form gains a padding-check
  checkbox, and the queue page a trailing-padding feature card
  (kept verbatim in the frozen Pages demo). Runtime comparison
  (manual expected runtime and public-source lookup) was
  considered and tabled: edition runtimes vary by minutes
  (Stargate lists 116–130 across versions), so a lookup cannot
  tell padding from a director's cut — the local overlap check
  can.
- New `tests/test_padding_check.py` (22 checks): parse/aggregate
  units, flag-token precedence, and synthetic padded /
  credits-like / silent-tail / normal / no-audio files, CLI
  validation, and an end-to-end scan. Dashboard-run suite gains
  the checkbox/argv check (20 checks). CI now runs ten suites.

## v2.7.0 — 2026-12-01: safe dashboard runs + refreshed frozen demo

- The local dashboard can now start the safe scripts from a
  **Safe runs** page (`/runs`, linked from the queue page):
  `video-scan` (whole directory, single file(s), or
  `--files-from` batch), `video-stills` (single / batch /
  compare, `--smart` / `--dedup` / `--count` / `--interval`),
  and a convert **dry-run only** (`hevc-convert --dry-run`,
  which lists what would convert and touches nothing). A real
  encode, a swap, and a replace stay CLI-only — there is no
  button for them, on purpose.
- Three guards, all enforced before any subprocess exists: runs
  are disabled in `--demo` mode (403), the request must come
  from loopback (127.0.0.1 / ::1 / localhost — a LAN browser
  gets 403, not a run), and only an allowlist of flags is
  accepted, with `--replace` / `--yes` / `--purge-backup` /
  `--remove-converted` / `--no-skip-done` / `--overwrite` as a
  second blocklist gate. Paths are passed as argv, never through
  a shell; missing files, flag-like paths, and out-of-range
  values are a 400 with no run recorded. Every run shows its
  exact command, status, exit code, and captured output on
  `/runs` and at `GET /api/runs[/<id>]`; a browser form POST
  redirects there, an API caller gets the run record as JSON.
- The frozen Pages demo now reflects the current tool instead
  of only the queue: the queue page carries feature cards for
  the v2.5.0 single-file/batch scan and the v2.6.0 smart stills
  (kept verbatim on Pages, they are plain text), the runs card
  links to a new frozen `runs.html`, and `runs.html` is a static
  preview of the Safe runs page — headings and field labels
  kept, every form stripped with a note that runs need the
  local dashboard. Freeze output is now 15 files. The dashboard
  itself is unchanged in kind: the queue view is still read-only
  for the library, and the dashboard still has no auth — bind
  loopback, as before.
- New `tests/test_dashboard_runs.py` (19 checks): a dashboard
  scan and a smart stills run that really run, a convert dry-run,
  400s that record no run, demo-mode 403, LAN-address 403,
  form-POST redirect, and the exact-argv run record. CI now runs
  `test_dashboard_runs.py` and `test_freeze.py` too (nine suites).

## v2.6.0 — 2026-12-01: smart stills (scene / dedup selection)

- `video-stills` gains `--smart` and `--dedup`: difference-based
  still selection instead of evenly spaced near-duplicates.
  `--smart` keeps scene changes (ffmpeg `select='gt(scene,…)'`,
  `--scene-threshold`, default 0.4); `--dedup` keeps only frames
  ffmpeg's `mpdecimate` did not drop as near-duplicates. Both are
  thinned by `--min-gap` (default 5s between kept stills) and
  capped by `--max-stills` (default 12, extra changes thinned
  evenly, first and last kept). A fully static video falls back
  to a single midpoint still under `--smart` (mpdecimate keeps
  frame 0 under `--dedup`) instead of twelve copies of the same
  frame. Works in `single`, `batch`, and `compare` — compare
  detects scenes on the original only, so both sides share the
  same timestamps. Detection decodes the video once, downscaled
  to 320px, so it costs roughly one extra playback-speed pass.
- The smart-only knobs error instead of being silently ignored:
  `--scene-threshold` / `--max-stills` / `--min-gap` without
  `--smart` / `--dedup`, `--smart` combined with `--count` /
  `--interval` / `--timestamps` / `--percents`, and out-of-range
  values all fail with a clear message.
- New `tests/test_stills_smart.py` (23 checks, synthetic
  black/white/red scene cuts + a static video): one still per
  scene for both modes, static fallbacks, cap and min-gap
  thinning, all validation errors, a real `--smart` extract
  (3 stills + manifest), and a `--smart` compare dry-run; CI
  runs it.

## v2.5.0 — 2026-12-01: single-file and batch scans

- `video-scan` no longer requires a whole directory. `--file <path>`
  (repeatable) scans exactly the named file(s) — one file, or a
  batch picked out of a directory — and `--files-from <list.txt>`
  reads one path per line (blank lines and `#` comments ignored,
  quotes stripped). A filename with `* ? [` is a glob against its
  parent directory, so `--file "F:\\Movies\\Warhammer*.mkv"` scans
  only the matches. `--dir`, if also given, is scanned too and
  duplicates are probed once.
- Explicit files bypass the extension filter and `--min-size-mb`
  (the user named them); a missing or non-video entry lands as an
  Error row and the run continues, instead of aborting. A
  `--files-from` list that cannot be read exits 2 with a clean
  error and no report. `--file` / `--files-from` alone never
  prompt for a directory. Report format is unchanged, so import,
  convert, swap, and the dashboard work exactly as before.
- Internals: the probe loop is now `_probe_paths()` shared by
  `scan_directory()` and the new `scan_files()`; `collect_explicit_files()`
  / `read_files_list()` / `explicit_scan_label()` are the new
  helpers. New `tests/test_scan_files.py` (17 checks, synthetic
  files): single file, repeated `--file` subset, `--files-from`,
  glob, missing file, `--dir` + `--file` union, missing list file.

## v2.4.4 — 2026-11-06: frozen demo on GitHub Pages

- `video_optimizer/freeze.py` (`python -m video_optimizer.freeze`)
  renders the demo dashboard to 14 static files via Flask's test
  client — queue, one page per status, one detail page per demo
  row, plus `api/queue.json` and `api/summary.json` — and rewrites
  them for static hosting: the filter form becomes links to the
  frozen status pages with a dated "Static snapshot" note, detail
  and JSON links point at frozen files, and the htmx script and
  polling attributes are removed (the summary is already rendered;
  polling would 404 on Pages). The theme picker is kept — it is
  pure client-side, so dark mode still works on Pages. Any render
  that does not return 200 fails loudly, and the output directory
  is rebuilt from scratch every run.
- `.github/workflows/pages.yml` freezes and deploys on every push
  to main (plus manual dispatch) at
  https://enonymous1.github.io/video-optimizer-suite/ — one-time
  setup, by hand: Settings → Pages → Source: GitHub Actions.
  13 new checks in `tests/test_freeze.py` cover the files, the
  rewrites, the JSON, and byte-identical re-freezes; the freeze
  is therefore also covered on PRs by the CI workflow.

## v2.4.3 — 2026-11-06: theme-aware dashboard

- Both dashboard pages are theme-aware, using the same scheme
  as the 208-scan / gas-auditor dashboards: CSS variables,
  OS default via `prefers-color-scheme`, a Theme picker
  (Auto / Light / Dark) in the header, the choice persisted
  per browser in localStorage under `hevc-theme`, and a
  pre-paint script so a saved dark theme never flashes white.
  `color-scheme` is set per theme so native controls follow,
  and the demo banner, cards, inputs, and detail `<pre>` all
  use theme tokens. With JavaScript disabled the picker does
  nothing and the OS preference still applies via CSS. 5 new
  dashboard checks cover the picker, the OS/stored-precedence
  rules, the pre-paint script, the detail page, and that no
  template placeholder text leaks into the page. Both inline
  scripts pass `node --check`.

## v2.4.2 — 2026-10-31: dashboard demo mode

- `video-dashboard --demo` serves the real dashboard on six
  invented sample rows (one per status and source kind: flat,
  DVD, camcorder) from a throwaway temp DB, with a "Demo mode"
  banner on the page. It never reads or writes a real
  `state.db`; `--db` is ignored in demo mode (with a note).
  This is the working example GitHub Pages cannot be: Pages is
  static, while the dashboard is a Flask app reading SQLite
  with live htmx filters. `create_app()` takes a `demo` flag;
  `write_demo_db()` builds the demo DB (same minimal shape the
  dashboard tests already used). 5 new dashboard checks cover
  the banner, the sample rows, the status filter, the detail
  page, and the banner's absence in non-demo mode.

## v2.4.1 — 2026-10-31: CI ffmpeg fix

First CI run (2026-10-31) failed on every job with
`FileNotFoundError: 'ffmpeg'`: GitHub's runner images do not
ship ffmpeg/ffprobe, and the workflow never installed them —
while its comment claimed the suites "exit 0 with a SKIP"
without ffmpeg, which was only true for the DVD/camcorder
suites. Fixed both halves:

- CI now installs ffmpeg on both runner OSes (`apt` on
  Ubuntu, `choco` on Windows, whose shim is already on PATH),
  so the encode suites run for real on CI instead of skipping.
- `test_smoke.py` and `test_swap_originals.py` now exit 0
  with a `SKIP: ffmpeg/ffprobe not on PATH` message when the
  tools are absent, instead of crashing — verified by running
  both suites with ffmpeg hidden from PATH.

## v2.4.0 — 2026-10-31: package migration

The flat root scripts are gone. All code lives in the
`video_optimizer/` package, installable with
`pip install -e .`, which provides the console scripts
`video-scan`, `video-state`, `hevc-convert`,
`swap-originals`, `video-pipeline`, `video-dashboard`,
`video-stills`, `crf-test`, `dvd-ingest`, `camcorder-ingest`,
and `video-quality-check`. Without an install, every tool
still runs from the suite folder as
`python -m video_optimizer.<module>`. Module filenames are
unchanged inside the package, and no flags, defaults, or
behaviour changed in the migration — only imports, entry
points, and the commands in the README, Dockerfile, compose
file, and CI.

Cross-module subprocesses (pipeline → scanner/DVD/camcorder,
CRF test → stills) now invoke `python -m
video_optimizer.<module>` with the package root prepended to
`PYTHONPATH`, instead of running a sibling `.py` file; the
pipeline's `--analyzer` is now an override file path only
(the old sibling `video-meta-scan/` fallback is gone — the
bundled module is importable whenever the driver runs).
The old `sys.path.insert` hacks are deleted; modules import
each other with relative imports.

**Migrating an existing checkout (read before copying):**
robocopying the new tree over an old working folder does NOT
delete the old root `.py` files, so you would end up running
stale root scripts next to the new package. After copying,
delete exactly these from the old folder (and nothing else):
`video_optimizer_scan.py`, `state_manager.py`,
`hevc_convert.py`, `swap_originals.py`, `quality_check.py`,
`encoders.py`, `resources.py`, `common.py`, `pipeline.py`,
`dashboard.py`, `stills.py`, `crf_test.py`, `dvd_ingest.py`,
`camcorder_ingest.py`. Never use `robocopy /MIR` for this —
it would also delete `reports/`, `converted/`, and
`state.db`. Then `pip install -e .` (or use the `python -m`
forms) and run `python tests/test_smoke.py` to confirm the
new layout before any real run. A fresh extraction needs no
migration step.

### Staff review fixes, also in v2.4.0 (see REVIEW.md)

Safety and correctness fixes, all backwards-compatible in CLI
behaviour except where the old behaviour was the bug:

- `swap_originals.py`: publish rollback now uses the same
  cross-filesystem move helper as the backup step, so a rollback
  no longer fails with EXDEV when `--backup-dir` is on another
  drive; a shutdown during staging now refuses to publish
  (returns `interrupted`, original untouched); `--recover`
  now obeys the dry-run / `--yes` gates (a plan run writes no
  log and exits 0 / 2) and a real recovery returns 1 on failure;
  orphan staging cleanup is gated the same way; fast-probe
  tolerances are imported from `quality_check` instead of
  re-typed.
- `hevc_convert.py`: shutdown after verification now refuses to
  publish; backup numbering aligned with swap (first collision
  is `.1.bak`, not `.2.bak`); the backup path is recorded
  before the publish attempt and a failed rollback now reports
  where the original actually is instead of claiming "original
  untouched"; a failed publish never deletes a pre-existing
  final file.
- `encoders.py`: 12-bit sources keep 12-bit (was silently
  downconverted to 8-bit); unknown bit depths and unknown NVENC
  presets now raise instead of guessing.
- `video_optimizer_scan.py`: bit-depth parsing is suffix-based
  (NV12 is 8-bit, not 12-bit).
- `state_manager.py`: re-import no longer resets user-skipped
  or verified rows to pending; `CLAIMABLE` vs. `RETRYABLE`
  now documents that listing includes skipped jobs the claimer
  never takes.
- `dashboard.py`: Jinja autoescaping forced on (string
  templates were unescaped — a filename or `?q=` payload could
  render as live HTML); SQLite timeout raised to 30 s with a
  503 handler; LIKE wildcards escaped; queue page shows
  "Showing X of N".
- `common.py` (new): shared log / byte / duration formatting
  and atomic JSON writes, imported by the scanner, converter,
  and swap script.
- `.dockerignore` (new): `.git/`, reports, converted outputs,
  and `state.db` no longer bake into the image.
- Tests: new `tests/test_dashboard.py` (skips without Flask);
  new smoke checks for import preservation and claim-never-skips;
  new swap fixture for recover dry-run / no-`--yes`.
  CI now installs requirements and runs all five suites.
- `README.md`: rewritten — Description, Prerequisites,
  Installation, Local Development, Deployment, plus Guides,
  Troubleshooting, Security, and Contributing. Ten stale or
  wrong claims corrected (see REVIEW.md §5); the architecture
  diagram is `docs/assets/architecture.svg`.

## v2.3.0 — 2026-10-29

Swap already-converted files into place, without re-encoding:

- New `swap_originals.py`: pairs report `Output_Path` and/or
  conversion-log `Input_Path`/`Output_Path`/`New_Bytes` (never
  guesses from filenames; report/log disagreement skips the file),
  re-runs the full verify gate per file, stages a copy next to
  the original (same filesystem, so the publish is atomic even
  across drives), backs the original up (`.bak`, numbered on
  collision, or `--backup-dir`), atomically publishes, restores
  timestamps/permissions, copies the `.conversion.json` sidecar,
  rolls back on a failed publish, and offers `--recover` for
  interrupted swaps. Larger encodes are skipped unless
  `--allow-larger`; DVD jobs are refused. No `--yes`, no swap.
  Backups are never deleted by the script. New
  `tests/test_swap_originals.py` (23 checks, synthetic files).
- `hevc_convert.py`: the closing "re-run with --replace" message
  now points at `swap_originals.py` for already-converted files,
  because `--skip-done` would select nothing and `--no-skip-done`
  would re-encode everything. No encode behaviour changed.

## v2.2.0 — 2026-10-28

Camcorder ingest, folded in from `handbrake_camcorder_conversion`
as an ffmpeg HEVC lane (HandBrakeCLI dropped):

- New `camcorder_ingest.py`: `.mod` / `.tod` / `.m2t` plus the
  camcorder formats the scanner already covers, one
  scanner-compatible row per file, with metadata sidecars
  (`.modd`, `.xmp`, `.xml`) and ffprobe `field_order` recorded.
- Converter: `--camcorder-mode auto` (default) applies `bwdif`
  only when `field_order` says interlaced; `deinterlace` forces
  it, `keep` never applies it. `--camcorder-metadata` merges
  metadata/sidecars with exiftool on the staging file before
  verification, falling back to sidecar copies only after a
  verified publish.
- State DB: `sidecar_files` / `field_order` columns via migration;
  pipeline `--camcorder-dir`; dashboard source-kind filter.
- New `tests/test_camcorder_ingest.py`.

## v2.1.0 — 2026-10-27

DVD ingest, folded in from `ss-py-ffmpeg-conversions`:

- New `dvd_ingest.py`: VIDEO_TS discovery, VTS grouping, IFO
  headers, one job per title set, menu preview frames.
- Converter: concat-demuxer encode with `bwdif` deinterlace,
  `--dvd-mode 480p` / `1080p` (Lanczos upscale), summed-reference
  verification; `--replace` refused for DVD jobs.
- State DB: `source_kind` / `source_files` / `video_ts_dir` /
  `vts_number` columns via migration; pipeline `--dvd-dir`.

## v2.0.0 — 2026-10-25

Initial suite: bundled ffprobe scanner (`video_optimizer_scan.py`),
SQLite state manager with atomic job claiming, HEVC converter
(x265 / NVENC / QSV) with staging + verify-before-publish +
opt-in `--replace` with `.bak` backup, standalone verifier
(`quality_check.py`), resource sizing (`resources.py`), Flask
dashboard, and the `pipeline.py` driver.
