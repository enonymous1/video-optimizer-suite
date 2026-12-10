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
    _ENGLISH_LANGS,
    _is_lossless_audio,
    _stream_est_mb,
    _stream_language,
    _stream_title,
    find_video_files,
    probe_file,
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


def show_key(name: str) -> frozenset:
    """Normalized show-name words from a filename.

    Everything before the episode id, minus year and scene tags:
    "Avatar.The.Last.Airbender.S02E03.2160p..." and "Avatar - The
    Last Airbender (2024) - S02E03 - ..." both yield
    {avatar, the, last, airbender}.
    """
    stem = Path(name).stem
    match = re.search(r"[Ss][0-9]{1,2}[Ee][0-9]{1,3}|[0-9]{1,2}x[0-9]{2}",
                      stem)
    if match:
        stem = stem[:match.start()]
    stem = re.sub(r"\([0-9]{4}\)", " ", stem)
    words = re.findall(r"[a-z0-9]+", stem.lower())
    return frozenset(w for w in words if w not in ("the", "a", "an"))


def _same_show(a: frozenset, b: frozenset) -> bool:
    if not a or not b:
        return False
    return len(a & b) / max(len(a), len(b)) >= 0.5


def _library_candidates(staging: list[Path],
                        library_roots: list[Path]) -> list[Path]:
    """Library files sharing show + episode id with a staging file.

    Episode id alone matches every show's S02E01 (865 files on a
    real library); show-name words narrow it to the actual show.
    Filename-only matching: walking names is cheap even on a big
    library; probing/fingerprinting is reserved for candidates.
    """
    wanted = {(dupes.parse_episode_id(p.name), show_key(p.name))
              for p in staging}
    wanted = {(ep, key) for ep, key in wanted if ep}
    if not wanted:
        return []
    out = []
    for root in library_roots:
        for path in find_video_files(root, 0):
            ep = dupes.parse_episode_id(path.name)
            if ep and any(ep == w_ep and _same_show(show_key(path.name),
                                                    w_key)
                          for w_ep, w_key in wanted):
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


_COMMENTARY_WORDS = ("commentary", "descriptive", "audio description",
                     "director")


def classify_audio_tracks(streams: list[dict],
                          duration_s: float | None) -> list[dict]:
    """Per-track keep/remove/review suggestion with reason.

    Rules: known non-English -> remove candidate; untagged ->
    review (might be the English track, never auto-remove);
    commentary/descriptive -> keep (content, not a duplicate);
    duplicate English mixes -> keep the widest, rest remove
    candidates; lossless -> review (keep if the playback chain
    uses it); a non-English/commentary default while a plain
    English track exists -> review (wrong default).
    """
    audio = [s for s in streams if s.get("codec_type") == "audio"]
    tracks = []
    for s in audio:
        lang = _stream_language(s).lower()
        title = _stream_title(s) or ""
        tracks.append({
            "index": s.get("index"), "codec": s.get("codec_name"),
            "channels": s.get("channels"), "language": lang,
            "title": title or None,
            "est_mb": _stream_est_mb(s, duration_s),
            "default": bool((s.get("disposition") or {}).get("default")),
            "commentary": any(w in title.lower()
                              for w in _COMMENTARY_WORDS),
            "lossless": _is_lossless_audio(s),
            "suggestion": "KEEP", "reason": "primary track",
        })
    plain_english = [t for t in tracks
                     if t["language"] in _ENGLISH_LANGS
                     and not t["commentary"]]
    if plain_english:
        best = max(plain_english,
                   key=lambda t: (t["channels"] or 0,
                                  t["est_mb"] or 0))
        for t in plain_english:
            if t is not best:
                t["suggestion"] = "REMOVE"
                t["reason"] = ("duplicate English mix (keeping "
                               f"{best['channels']}ch track "
                               f"#{best['index']})")
    for t in tracks:
        if t["commentary"]:
            t["suggestion"] = "KEEP"
            t["reason"] = "commentary/descriptive (content)"
        elif t["language"] not in _ENGLISH_LANGS:
            if t["language"] in ("?", "und", ""):
                t["suggestion"] = "REVIEW"
                t["reason"] = "untagged language (verify before removing)"
            else:
                t["suggestion"] = "REMOVE"
                t["reason"] = f"non-English ({t['language']})"
        elif t["lossless"] and t["suggestion"] == "KEEP":
            t["suggestion"] = "REVIEW"
            t["reason"] = "lossless (keep if playback chain uses it)"
        if (t["default"] and plain_english
                and (t["commentary"]
                     or t["language"] not in _ENGLISH_LANGS)):
            t["suggestion"] = "REVIEW"
            t["reason"] = "default track is not plain English"
    return tracks


def audio_review(path: Path) -> list[dict]:
    """Classify a file's audio tracks; [] when unprobeable."""
    try:
        info = probe_file(path)
    except RuntimeError:
        return []
    fmt = info.get("format", {}) or {}
    try:
        duration = float(fmt["duration"])
    except (KeyError, TypeError, ValueError):
        duration = None
    return classify_audio_tracks(info.get("streams", []) or [], duration)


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
    ap.add_argument("--no-dupes", action="store_true",
                    help="skip duplicate checking entirely "
                         "(staging-internal and library)")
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

    if args.no_dupes:
        dupe_map = {}
    else:
        library = _library_candidates(staging, library_roots)
        if library:
            print(f"Duplicate-checking against {len(library)} "
                  "same-show same-episode library file(s) ...",
                  flush=True)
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
        tracks = audio_review(Path(path)) if not row.get("Error") else []
        remove_mb = sum(t["est_mb"] or 0 for t in tracks
                        if t["suggestion"] == "REMOVE")
        if verdict == "OK" and (
                remove_mb >= _TRACK_BLOAT_MB
                or any(t["suggestion"] == "REVIEW"
                       and "default" in t["reason"] for t in tracks)):
            verdict = "REVIEW"
            if remove_mb >= _TRACK_BLOAT_MB:
                reasons.append(
                    f"removable audio tracks ~{remove_mb:.0f} MB "
                    "(see audio review)")
        results.append({"path": path, "verdict": verdict,
                        "reasons": reasons, "audio_tracks": tracks})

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
            tracks = r.get("audio_tracks") or []
            if len(tracks) > 1 or any(
                    t["suggestion"] != "KEEP" for t in tracks):
                lines.append("  - audio review:")
                for t in tracks:
                    size = (f"~{t['est_mb']:.0f} MB"
                            if t["est_mb"] is not None else "size ?")
                    lines.append(
                        f"    - #{t['index']} {t['codec']} "
                        f"{t['channels']}ch {t['language']} {size}"
                        f"{' [default]' if t['default'] else ''}"
                        f"{' ' + repr(t['title']) if t['title'] else ''}"
                        f": **{t['suggestion']}** ({t['reason']})")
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
