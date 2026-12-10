#!/usr/bin/env python3
"""Ingest check: vet new files in staging before they join the library.

One command, one go/no-go report per file:

  video-ingest-check --dir I:\\data\\staging \\
      --library "I:\\data\\media\\tv" --out-dir reports\\ingest

Checks, in order:
  1. Probe scan of staging (codec/bitrate candidate rating, baked-in
     bars via cropdetect, subtitle/audio track bloat, probe errors).
  2. Duplicate check: staging files against each other and against
     library files sharing an episode id (SxxEyy) -- the re-added
     episode under different numbering is the expensive mistake.
     Library files are matched by filename first, so only same-episode
     candidates get probed/fingerprinted, never the whole library.
  3. Naming: canonical "Show (Year) - SxxEyy - Title" or a movie
     "Title (Year)" shape; anything else is flagged for rename.

Verdicts: BLOCK (probe error, or duplicate of library/staging),
REVIEW (convert candidate, bars, track bloat, no subtitles,
non-canonical name), OK. Exit 1 if any BLOCK, else 0; 2 on usage
errors. Read-only: nothing is moved, renamed, converted, or deleted.
"""
from __future__ import annotations

import argparse
import concurrent.futures
import json
import re
import shutil
import sys
from pathlib import Path

from video_optimizer import dupes
from video_optimizer.video_optimizer_scan import (
    find_video_files,
    scan_directory,
)

_CANONICAL_EPISODE = re.compile(
    r" \([0-9]{4}\) - S[0-9]{2}E[0-9]{2} - ")
_CANONICAL_MOVIE = re.compile(r" \([0-9]{4}\)")
_TRACK_BLOAT_MB = 100.0


def naming_ok(name: str) -> bool:
    """Canonical episode or movie naming shape."""
    if dupes.parse_episode_id(name):
        return bool(_CANONICAL_EPISODE.search(name))
    return bool(_CANONICAL_MOVIE.search(name))


def _library_candidates(staging: list[Path],
                        library_roots: list[Path]) -> list[Path]:
    """Library files sharing an episode id with a staging file.

    Filename-only matching: walking names is cheap even on a big
    library; probing/fingerprinting is reserved for candidates.
    """
    wanted = {dupes.parse_episode_id(p.name) for p in staging}
    wanted.discard(None)
    if not wanted:
        return []
    out = []
    for root in library_roots:
        for path in find_video_files(root, 0):
            if dupes.parse_episode_id(path.name) in wanted:
                out.append(path)
    return out


def _dupe_map(staging: list[Path], library: list[Path],
              threads: int) -> dict[str, list[str]]:
    """Map staging path -> paths it duplicates (staging or library)."""
    paths = staging + library
    with concurrent.futures.ThreadPoolExecutor(
            max_workers=max(1, threads)) as pool:
        infos = [i for i in pool.map(dupes._probe, paths) if i]
        fingerprints = list(pool.map(dupes._fingerprint, infos))
    for info, fp in zip(infos, fingerprints):
        info["fingerprint"] = fp
    by_size: dict[int, list[dict]] = {}
    for info in infos:
        by_size.setdefault(info["size_bytes"], []).append(info)
    for same in by_size.values():
        if len(same) > 1:
            for info in same:
                try:
                    info["sha256"] = dupes._sha256(Path(info["path"]))
                except OSError as exc:
                    print(f"warning: cannot hash {info['path']}: {exc}")
    staging_set = {str(p) for p in staging}
    result = dupes.find_duplicates(infos)
    out: dict[str, list[str]] = {}
    for group in result["groups"]:
        members = [f["path"] for f in group["files"]]
        for member in members:
            if member in staging_set:
                out[member] = [m for m in members if m != member]
    return out


def verdict_for(row: dict, dupes_of: list[str]) -> tuple[str, list[str]]:
    """(verdict, reasons) for one staging scan row."""
    reasons: list[str] = []
    if row.get("Error"):
        return "BLOCK", [f"probe error: {row['Error']}"]
    if dupes_of:
        reasons.append("duplicates: " + "; ".join(dupes_of))
        return "BLOCK", reasons
    candidate = row.get("Optimization_Candidate") or ""
    if candidate.startswith("High"):
        reasons.append(f"convert candidate ({candidate}): "
                       f"{row.get('Candidate_Reason') or ''}".strip())
    if row.get("Crop_Bars") in ("letterbox", "pillarbox", "both"):
        reasons.append(f"baked-in bars: {row['Crop_Bars']} "
                       f"({row.get('Cropdetect_Crop') or '?'})")
    bloat_mb = sum(row.get(k) or 0 for k in (
        "NonEnglish_Audio_Savings_MB",
        "NonEnglish_Subtitle_Savings_MB"))
    if bloat_mb >= _TRACK_BLOAT_MB:
        reasons.append(f"non-English track bloat ~{bloat_mb:.0f} MB")
    if not row.get("Subtitle_Stream_Count"):
        reasons.append("no embedded subtitles (Bazarr after import)")
    if not naming_ok(row.get("Filename") or ""):
        reasons.append("non-canonical name (rename before import)")
    return ("REVIEW" if reasons else "OK"), reasons


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(
        description="Vet staging files before they join the library.")
    ap.add_argument("--dir", required=True, help="staging directory")
    ap.add_argument("--library", action="append", default=[],
                    help="library root to check duplicates against "
                         "(repeatable)")
    ap.add_argument("--out-dir", default="reports/ingest")
    ap.add_argument("--threads", type=int, default=4)
    ap.add_argument("--no-cropdetect", action="store_true",
                    help="skip baked-in-bars sampling")
    args = ap.parse_args(argv)

    if not shutil.which("ffmpeg") or not shutil.which("ffprobe"):
        print("ERROR: ffmpeg/ffprobe not found on PATH. If installed "
              "but off PATH (the WinGet trap), run:  "
              "video-doctor --fix-path", file=sys.stderr)
        return 2
    staging_root = Path(args.dir)
    if not staging_root.is_dir():
        print(f"ERROR: Directory not found: {staging_root}",
              file=sys.stderr)
        return 2
    library_roots = [Path(p) for p in args.library]
    for root in library_roots:
        if not root.is_dir():
            print(f"ERROR: Library not found: {root}", file=sys.stderr)
            return 2

    staging = find_video_files(staging_root, 0)
    if not staging:
        print("ERROR: no video files in staging.", file=sys.stderr)
        return 2
    print(f"Checking {len(staging)} staging file(s) ...", flush=True)

    crop_opts = None if args.no_cropdetect else {
        "samples": 8, "limit": 24}
    rows, _errors = scan_directory(
        staging_root, args.threads, 0, crop_opts=crop_opts)

    library = _library_candidates(staging, library_roots)
    if library:
        print(f"Duplicate-checking against {len(library)} "
              "same-episode library file(s) ...", flush=True)
    dupe_map = _dupe_map(staging, library, args.threads)

    results = []
    for row in rows:
        path = row.get("Path") or ""
        # Scan rows carry resolved paths; staging list may not.
        dupes_of = dupe_map.get(path) or dupe_map.get(
            str(Path(path))) or []
        if not dupes_of:
            for key, value in dupe_map.items():
                if Path(key).resolve() == Path(path).resolve():
                    dupes_of = value
                    break
        verdict, reasons = verdict_for(row, dupes_of)
        results.append({"path": path, "verdict": verdict,
                        "reasons": reasons})

    counts = {v: sum(1 for r in results if r["verdict"] == v)
              for v in ("BLOCK", "REVIEW", "OK")}
    out_dir = Path(args.out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    lines = ["# Ingest check", "",
             f"- Staging: `{staging_root}` ({len(results)} files)",
             f"- Library: {', '.join(str(r) for r in library_roots) or 'none'}",
             (f"- BLOCK {counts['BLOCK']} / REVIEW {counts['REVIEW']} "
              f"/ OK {counts['OK']}"), ""]
    for verdict in ("BLOCK", "REVIEW", "OK"):
        group = [r for r in results if r["verdict"] == verdict]
        if not group:
            continue
        lines += [f"## {verdict}", ""]
        for r in group:
            lines.append(f"- `{r['path']}`")
            lines += [f"  - {reason}" for reason in r["reasons"]]
        lines.append("")
    md_path = out_dir / "ingest_report.md"
    md_path.write_text("\n".join(lines), encoding="utf-8")
    (out_dir / "ingest_report.json").write_text(
        json.dumps(results, indent=2), encoding="utf-8")

    print(f"BLOCK {counts['BLOCK']} / REVIEW {counts['REVIEW']} "
          f"/ OK {counts['OK']}")
    print(f"Report: {md_path}")
    return 1 if counts["BLOCK"] else 0


if __name__ == "__main__":
    raise SystemExit(main())
