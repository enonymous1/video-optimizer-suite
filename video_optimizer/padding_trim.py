#!/usr/bin/env python3
"""
padding_trim.py -- preview + proposed trim for trailing padding.

The companion to `video-scan --padding-check` (v2.8.0). The scan
flags long black / silent runs; this tool answers "show me, and
what exactly would you cut?" without touching the original:

    video-padding-trim --file "Stargate (1994).mkv" --out-dir preview/stargate

Default run (the preview):
* re-runs the blackdetect + silencedetect check on the one file,
* proposes a cut point ONLY from the black-AND-silent overlap to
  end-of-file (credits carry music/text, so black alone or
  silence alone is not enough evidence to propose a trim),
* writes preview stills either side of the cut, a short
  stream-copied preview clip spanning it, proposal.md, and
  padding_preview_manifest.json into --out-dir,
* prints the exact trim command and the exact go-ahead command.
  Nothing is trimmed, overwritten, or replaced.

Go-ahead run (explicit, CLI-only):

    video-padding-trim --file "Stargate (1994).mkv" --out-dir preview/stargate --cut-at 7262 --apply-trim

--apply-trim writes a NEW file (default <stem>.trimmed<ext> in
--out-dir, or --trim-out) by stream copy, refuses to overwrite
an existing file without --overwrite, refuses to write over the
input, and verifies the result's duration/streams afterwards.
The original is never modified; replacing it stays a separate
manual decision. --dry-run prints the proposal and exact
commands and writes nothing at all.

--cut-at (seconds, 1:30, or 0:01:30) overrides the detected cut,
for when the preview shows the proposal is a few seconds off.
"""
from __future__ import annotations

import argparse
import json
import shutil
import subprocess
import sys
from pathlib import Path

from .stills import fmt_hms, parse_time, sanitize_stem
from .video_optimizer_scan import (
    PADDING_DETECT_SECONDS,
    PADDING_FLAG_SECONDS,
    SILENCE_DB,
    detect_padding,
    probe_file,
)

DEFAULT_KEEP_SECONDS = 2.0     # tail kept past the overlap start
DEFAULT_PREVIEW_SECONDS = 30.0  # preview window either side of the cut


def propose_cut(duration: float, pad: dict | None,
                min_seconds: float = PADDING_FLAG_SECONDS,
                keep_seconds: float = DEFAULT_KEEP_SECONDS,
                cut_at: float | None = None,
                video_duration: float | None = None,
                audio_duration: float | None = None) -> dict:
    """Proposed cut verdict from a padding-check result.

    Two kinds of evidence propose a trim:
    * the black-AND-silent overlap to EOF (black alone may be
      credits with music, silence alone a silent end card), and
    * a stream-duration mismatch: one stream ends well before
      the container does while the other is silent/black across
      the whole excess (the Stargate case, 2026-12-07: video
      ends at 2:09:39, the silent audio track runs to 7:13:45,
      so there is no black picture left to overlap with).
    --cut-at overrides detection. Returns {cut_seconds, basis,
    warnings}; cut_seconds is None when no trim is proposed.
    """
    warnings: list[str] = []
    pad = pad or {}
    overlap = pad.get("Trailing_Black_Silence_Seconds")
    trailing_black = pad.get("Trailing_Black_Seconds")
    trailing_silence = pad.get("Trailing_Silence_Seconds")
    overlap_proposes = overlap is not None and overlap >= min_seconds
    if (overlap_proposes and trailing_black is not None
            and trailing_black > overlap + 5):
        warnings.append(
            "Black starts well before the silence does (credits "
            "with music?): the proposed cut keeps that audio and "
            "only removes the black+silent overlap.")
    if (overlap_proposes and trailing_silence is not None
            and trailing_silence > overlap + 5):
        warnings.append(
            "Silence starts well before the black does: the "
            "proposed cut keeps that picture and only removes "
            "the black+silent overlap.")
    if cut_at is not None:
        return {"cut_seconds": round(cut_at, 3), "basis": "manual --cut-at",
                "warnings": warnings}
    if overlap is not None and overlap >= min_seconds:
        cut = duration - overlap + keep_seconds
        if cut >= duration:
            warnings.append(
                "--keep-seconds covers the whole overlap; "
                "no trim proposed.")
            return {"cut_seconds": None, "basis": "overlap kept whole",
                    "warnings": warnings}
        return {"cut_seconds": round(cut, 3),
                "basis": (f"black+silent overlap {overlap:.1f}s to EOF, "
                          f"keeping {keep_seconds:.1f}s of tail"),
                "warnings": warnings}
    # Stream-duration mismatch: the shorter stream has ended and
    # the longer one carries only silence/black across the excess,
    # so no overlap can form -- there is no picture (or no audio)
    # left to overlap with.
    for shorter, shorter_name, longer_name, trailing_other, other_word in (
            (video_duration, "video", "audio", trailing_silence, "silent"),
            (audio_duration, "audio", "video", trailing_black, "black")):
        if not shorter or trailing_other is None:
            continue
        excess = duration - shorter
        if excess < min_seconds or trailing_other < excess - 5:
            continue
        cut = shorter + keep_seconds
        if cut >= duration:
            continue
        return {"cut_seconds": round(cut, 3),
                "basis": (f"{shorter_name} stream ends at "
                          f"{fmt_hms(shorter)}; the {longer_name} "
                          f"stream runs {excess:.1f}s past it and is "
                          f"{other_word} throughout, keeping "
                          f"{keep_seconds:.1f}s of tail"),
                "warnings": warnings}
    if trailing_black is not None and trailing_black >= min_seconds:
        warnings.append(
            "Trailing black without matching silence: no trim "
            "proposed (could be credits with music). Preview "
            "still generated; use --cut-at to propose manually.")
    elif trailing_silence is not None and trailing_silence >= min_seconds:
        warnings.append(
            "Trailing silence without matching black: no trim "
            "proposed (could be a silent end card). Preview "
            "still generated; use --cut-at to propose manually.")
    elif overlap is None and trailing_black is None:
        warnings.append(
            "Padding check could not establish a verdict "
            "(decode failed or no streams); no trim proposed.")
    else:
        warnings.append(
            f"No trailing black+silent overlap at/above "
            f"{min_seconds:.0f}s; no trim proposed.")
    return {"cut_seconds": None, "basis": "no trim proposed",
            "warnings": warnings}


def preview_timestamps(anchor: float, duration: float,
                       preview_seconds: float) -> list[float]:
    """Still timestamps either side of the cut/anchor, clamped."""
    offsets = [-preview_seconds, -10.0, -2.0, 2.0, 10.0,
               preview_seconds]
    times: list[float] = []
    for off in offsets:
        t = round(min(max(anchor + off, 0.0), max(duration - 0.5, 0.0)), 1)
        if t not in times:
            times.append(t)
    return sorted(times)


def build_trim_argv(source: Path, output: Path, cut_seconds: float,
                    overwrite: bool = False) -> list[str]:
    """Exact stream-copy trim argv. -n (never overwrite) unless
    --overwrite was explicitly given, which switches to -y."""
    return ["ffmpeg", "-hide_banner", "-loglevel", "error", "-nostdin",
            "-y" if overwrite else "-n",
            "-i", str(source), "-t", f"{cut_seconds:.3f}",
            "-map", "0", "-c", "copy", str(output)]


def _display(argv: list[str]) -> str:
    return subprocess.list2cmdline(argv)


def _probe_summary(path: Path) -> dict:
    info = probe_file(path)
    fmt = info.get("format", {}) or {}
    streams = info.get("streams", []) or []
    try:
        duration = float(fmt["duration"])
    except (KeyError, TypeError, ValueError):
        duration = None
    def _stream_duration(codec_type: str) -> float | None:
        for stream in streams:
            if stream.get("codec_type") == codec_type:
                try:
                    return float(stream["duration"])
                except (KeyError, TypeError, ValueError):
                    return None
        return None

    return {
        "duration": duration,
        "has_video": any(s.get("codec_type") == "video" for s in streams),
        "has_audio": any(s.get("codec_type") == "audio" for s in streams),
        "stream_count": len(streams),
        "video_duration": _stream_duration("video"),
        "audio_duration": _stream_duration("audio"),
    }


def _run_ffmpeg(argv: list[str], timeout: int = 900) -> tuple[bool, str]:
    try:
        proc = subprocess.run(argv, capture_output=True, text=True,
                              encoding="utf-8", errors="replace",
                              timeout=timeout, check=False)
    except (FileNotFoundError, subprocess.TimeoutExpired) as exc:
        return False, str(exc)
    if proc.returncode != 0:
        lines = [line.strip() for line in (proc.stderr or "").splitlines()
                 if line.strip()]
        return False, " | ".join(lines[-2:])[-300:]
    return True, ""


def _make_preview(source: Path, out_dir: Path, anchor: float,
                  cut_seconds: float | None, duration: float,
                  has_video: bool, preview_seconds: float,
                  overwrite: bool,
                  video_duration: float | None = None) -> dict:
    """Preview stills + clip around the anchor. Returns file lists
    and failures; a failed still/clip is reported, never fatal to
    the proposal itself. Stills clamp to the video stream's own
    duration: past its end there is no frame to grab (the
    Stargate case, where the container runs hours past the
    picture)."""
    result: dict = {"stills": [], "clip": None, "failures": []}
    if has_video:
        still_duration = min(duration, video_duration or duration)
        for i, t in enumerate(
                preview_timestamps(anchor, still_duration,
                                   preview_seconds), 1):
            side = ("keep" if cut_seconds is not None and t < cut_seconds
                    else "drop" if cut_seconds is not None else "check")
            name = f"still_{i:03d}_{side}_t{round(t)}s.jpg"
            out_path = out_dir / name
            if out_path.exists() and not overwrite:
                result["stills"].append(
                    {"timestamp_s": t, "side": side, "file": name,
                     "reused": True})
                continue
            argv = ["ffmpeg", "-hide_banner", "-loglevel", "error",
                    "-nostdin", "-y", "-ss", f"{t:.3f}", "-i", str(source),
                    "-frames:v", "1", "-vf", "scale=640:-2",
                    "-q:v", "3", str(out_path)]
            ok, err = _run_ffmpeg(argv, timeout=300)
            if ok and out_path.is_file() and out_path.stat().st_size > 0:
                result["stills"].append(
                    {"timestamp_s": t, "side": side, "file": name})
            else:
                result["failures"].append(f"still @{t:.1f}s: {err}")
    clip_start = max(0.0, anchor - preview_seconds)
    clip_len = min(duration - clip_start, preview_seconds * 2)
    if clip_len > 0:
        clip_path = out_dir / "preview_clip.mkv"
        if clip_path.exists() and not overwrite:
            result["clip"] = {"file": clip_path.name,
                              "start_s": round(clip_start, 3),
                              "length_s": round(clip_len, 3),
                              "reused": True}
        else:
            argv = ["ffmpeg", "-hide_banner", "-loglevel", "error",
                    "-nostdin", "-y", "-ss", f"{clip_start:.3f}",
                    "-i", str(source), "-t", f"{clip_len:.3f}",
                    "-map", "0", "-c", "copy", str(clip_path)]
            ok, err = _run_ffmpeg(argv, timeout=900)
            if ok and clip_path.is_file() and clip_path.stat().st_size > 0:
                result["clip"] = {"file": clip_path.name,
                                  "start_s": round(clip_start, 3),
                                  "length_s": round(clip_len, 3)}
            else:
                result["failures"].append(f"preview clip: {err}")
    return result


def _proposal_md(manifest: dict) -> str:
    pad = manifest.get("padding") or {}
    cut = manifest.get("cut_seconds")
    lines = [
        f"# Padding preview + proposed trim — {manifest['source_name']}",
        "",
        f"- Source: `{manifest['source']}`",
        (f"- Duration: {fmt_hms(manifest['duration_s'])} "
        f"({manifest['duration_s']:.1f}s)"),
        (f"- Trailing black: {pad.get('Trailing_Black_Seconds')}s; "
        f"trailing silence: {pad.get('Trailing_Silence_Seconds')}s; "
        f"black+silent overlap: "
        f"{pad.get('Trailing_Black_Silence_Seconds')}s"),
        f"- Last content: {pad.get('Last_Content_Seconds')}s",
    ]
    for label, key in (("Video stream duration", "video_duration_s"),
                       ("Audio stream duration", "audio_duration_s")):
        stream_s = manifest.get(key)
        if stream_s and abs(manifest["duration_s"] - stream_s) > 30:
            lines.append(f"- {label}: {fmt_hms(stream_s)} "
                         f"({stream_s:.1f}s) -- differs from the "
                         "container duration above")
    if cut is not None:
        lines += [
            (f"- **Proposed cut: {fmt_hms(cut)} ({cut:.1f}s)** — "
            f"{manifest['basis']}"),
            (f"- Keeps {fmt_hms(cut)}, drops "
            f"{manifest['duration_s'] - cut:.1f}s of trailing padding"),
            (f"- Trimmed file would be: `{manifest['trim_out']}` "
            "(new file; the original is never modified)"),
            "",
            "## Exact trim command (stream copy, no re-encode)",
            "",
            "```",
            manifest["trim_command"],
            "```",
            "",
            ("Stream copy cuts on packet boundaries, so the "
            "result may run a few seconds past the cut point; "
            "the apply run verifies and reports the actual "
            "duration."),
            "",
            "## Go ahead",
            "",
            ("Check the preview stills/clip first (keep = before "
            "the cut, drop = after it). If the cut point is "
            "right, run:"),
            "",
            "```powershell",
            manifest["apply_command"],
            "```",
            "",
            ("That writes the new trimmed file only. Replacing "
            "the original afterwards is a separate manual step."),
        ]
    else:
        lines += [
            ("- **No trim proposed** — "
            f"{manifest['basis']}."),
            "",
            ("The preview stills/clip around the last-content "
            "point are still generated so you can judge for "
            "yourself. To propose a cut manually, re-run with "
            "`--cut-at <seconds or H:MM:SS>`."),
        ]
    for warning in manifest.get("warnings") or []:
        lines.append(f"- Warning: {warning}")
    preview = manifest.get("preview") or {}
    if preview.get("stills") or preview.get("clip"):
        lines += ["", "## Preview files", ""]
        for still in preview.get("stills") or []:
            lines.append(
                f"- `{still['file']}` — {still['side']} side, "
                f"@ {fmt_hms(still['timestamp_s'])}")
        if preview.get("clip"):
            clip = preview["clip"]
            lines.append(
                f"- `{clip['file']}` — clip from "
                f"{fmt_hms(clip['start_s'])}, {clip['length_s']:.0f}s, "
                "spanning the cut point")
    for failure in preview.get("failures") or []:
        lines.append(f"- Preview failure: {failure}")
    if manifest.get("trim_result"):
        tr = manifest["trim_result"]
        lines += ["", "## Trim result", "",
                  (f"- Wrote `{tr['file']}` "
                  f"({tr['size_mb']} MB, duration "
                  f"{fmt_hms(tr['duration_s'])}, "
                  f"{tr['stream_count']} streams)")]
    lines.append("")
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(
        description="Preview trailing black/silent padding and "
                    "propose (or, with --apply-trim, write) a "
                    "trimmed copy. The original is never modified.")
    ap.add_argument("--file", type=Path, required=True,
                    help="The one video file to check")
    ap.add_argument("--out-dir", type=Path, default=None,
                    help="Preview/proposal output directory "
                         "(default: padding-preview/<stem>)")
    ap.add_argument("--dry-run", action="store_true",
                    help="Print the proposal + exact commands; "
                         "write nothing")
    ap.add_argument("--apply-trim", action="store_true",
                    help="Go ahead: write the trimmed NEW file "
                         "(stream copy). Without this, preview + "
                         "proposal only")
    ap.add_argument("--trim-out", type=Path, default=None,
                    help="Trimmed output path (default: "
                         "<out-dir>/<stem>.trimmed<ext>)")
    ap.add_argument("--overwrite", action="store_true",
                    help="Allow overwriting preview/trim outputs "
                         "(never the input file)")
    ap.add_argument("--cut-at", default=None,
                    help="Manual cut point: seconds, 1:30, or "
                         "0:01:30 (overrides detection)")
    ap.add_argument("--keep-seconds", type=float,
                    default=DEFAULT_KEEP_SECONDS,
                    help="Tail kept past the overlap start "
                         f"(default: {DEFAULT_KEEP_SECONDS:.0f})")
    ap.add_argument("--preview-seconds", type=float,
                    default=DEFAULT_PREVIEW_SECONDS,
                    help="Preview window either side of the cut "
                         f"(default: {DEFAULT_PREVIEW_SECONDS:.0f})")
    ap.add_argument("--padding-min-seconds", type=float,
                    default=PADDING_FLAG_SECONDS,
                    help="Overlap at/above this proposes a trim "
                         f"(default: {PADDING_FLAG_SECONDS:.0f})")
    ap.add_argument("--padding-detect-seconds", type=float,
                    default=PADDING_DETECT_SECONDS,
                    help="Shortest run to detect "
                         f"(default: {PADDING_DETECT_SECONDS:.0f})")
    ap.add_argument("--silence-db", type=float, default=SILENCE_DB,
                    help=f"Silence noise floor in dB "
                         f"(default: {SILENCE_DB:.0f})")
    ap.add_argument("--skip-preview", action="store_true",
                    help="Proposal only; no stills/clip")
    args = ap.parse_args(argv)

    if not shutil.which("ffmpeg") or not shutil.which("ffprobe"):
        print("ERROR: ffmpeg/ffprobe not found on PATH.\n"
              "Run video-doctor to check prerequisites (on Windows "
              "it finds a WinGet-installed ffmpeg that never made "
              "it onto PATH, and --fix-path repairs that).",
              file=sys.stderr)
        return 2
    if not args.file.is_file():
        print(f"ERROR: file not found: {args.file}", file=sys.stderr)
        return 2
    if (args.padding_min_seconds <= 0
            or args.padding_detect_seconds <= 0
            or args.padding_detect_seconds > args.padding_min_seconds
            or not -100 <= args.silence_db <= 0
            or not 0 <= args.keep_seconds <= 60
            or not 5 <= args.preview_seconds <= 120):
        print("ERROR: padding thresholds must be > 0 with detect "
              "<= min, --silence-db in -100..0, --keep-seconds "
              "in 0..60, --preview-seconds in 5..120.",
              file=sys.stderr)
        return 2
    cut_at = None
    if args.cut_at is not None:
        try:
            cut_at = parse_time(args.cut_at)
        except argparse.ArgumentTypeError as exc:
            print(f"ERROR: --cut-at: {exc}", file=sys.stderr)
            return 2

    try:
        probe = _probe_summary(args.file)
    except RuntimeError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 2
    duration = probe["duration"]
    if not duration or duration <= 0:
        print("ERROR: could not read duration.", file=sys.stderr)
        return 2
    if cut_at is not None and not 0 < cut_at < duration:
        print(f"ERROR: --cut-at must be inside the file "
              f"(0..{duration:.1f}s).", file=sys.stderr)
        return 2

    print(f"Checking {args.file.name} ({fmt_hms(duration)}): "
          "decoding the whole file once for black + silence runs. "
          "A feature film takes minutes -- progress below.",
          flush=True)
    last_percent = [-1]

    def _progress(fraction: float) -> None:
        percent = int(fraction * 100)
        if percent != last_percent[0]:
            last_percent[0] = percent
            print(f"\r  padding check: {percent}% "
                  f"({fmt_hms(fraction * duration)} / "
                  f"{fmt_hms(duration)})", end="", flush=True)

    pad = detect_padding(
        args.file, duration, has_video=probe["has_video"],
        has_audio=probe["has_audio"],
        detect_seconds=args.padding_detect_seconds,
        silence_db=args.silence_db, progress=_progress)
    if last_percent[0] >= 0:
        print("\r  padding check: 100% -- done.          ", flush=True)
    proposal = propose_cut(
        duration, pad, min_seconds=args.padding_min_seconds,
        keep_seconds=args.keep_seconds, cut_at=cut_at,
        video_duration=probe["video_duration"],
        audio_duration=probe["audio_duration"])
    cut = proposal["cut_seconds"]

    out_dir = args.out_dir or (
        Path("padding-preview") / sanitize_stem(args.file.stem))
    suffix = args.file.suffix or ".mkv"
    trim_out = args.trim_out or (out_dir / f"{args.file.stem}.trimmed{suffix}")
    # Safety gates, before anything is written.
    try:
        same_as_input = trim_out.resolve() == args.file.resolve()
    except OSError:
        same_as_input = False
    if same_as_input:
        print("ERROR: --trim-out is the input file; the original "
              "is never overwritten.", file=sys.stderr)
        return 2
    if args.apply_trim and cut is None:
        print("ERROR: no trim proposed, so --apply-trim has "
              "nothing to write. Check the preview, or pass "
              "--cut-at to propose manually.", file=sys.stderr)
        return 2
    if args.apply_trim and trim_out.exists() and not args.overwrite:
        print(f"ERROR: trim output already exists: {trim_out} "
              "(pass --overwrite to replace it).", file=sys.stderr)
        return 2

    anchor = cut if cut is not None else (
        (pad or {}).get("Last_Content_Seconds") or duration)
    trim_argv = (build_trim_argv(args.file, trim_out, cut,
                                 overwrite=args.overwrite)
                 if cut is not None else None)
    apply_argv = ["video-padding-trim", "--file", str(args.file),
                  "--out-dir", str(out_dir)]
    if cut is not None:
        apply_argv += ["--cut-at", f"{cut:.3f}"]
    if args.trim_out is not None:
        apply_argv += ["--trim-out", str(trim_out)]
    apply_argv.append("--apply-trim")

    manifest: dict = {
        "source": str(args.file),
        "source_name": args.file.name,
        "duration_s": round(duration, 3),
        "video_duration_s": probe["video_duration"],
        "audio_duration_s": probe["audio_duration"],
        "padding": pad,
        "cut_seconds": cut,
        "basis": proposal["basis"],
        "warnings": proposal["warnings"],
        "trim_out": str(trim_out) if cut is not None else None,
        "trim_command": _display(trim_argv) if trim_argv else None,
        "apply_command": _display(apply_argv) if cut is not None else None,
        "preview": None,
        "trim_result": None,
    }

    print(f"{args.file.name}: duration {fmt_hms(duration)}")
    if pad:
        print(f"  trailing black {pad.get('Trailing_Black_Seconds')}s, "
              f"silence {pad.get('Trailing_Silence_Seconds')}s, "
              f"overlap {pad.get('Trailing_Black_Silence_Seconds')}s, "
              f"last content {pad.get('Last_Content_Seconds')}s")
    if cut is not None:
        print(f"  proposed cut {fmt_hms(cut)} ({cut:.1f}s) — "
              f"{proposal['basis']}")
        print(f"  trim command: {manifest['trim_command']}")
    else:
        print(f"  no trim proposed — {proposal['basis']}")
    for warning in proposal["warnings"]:
        print(f"  warning: {warning}")

    if args.dry_run:
        print("  [dry-run] nothing written.")
        if cut is not None:
            print(f"  go ahead with: {manifest['apply_command']}")
        return 0

    out_dir.mkdir(parents=True, exist_ok=True)
    if not args.skip_preview:
        print("Writing preview stills + clip...", flush=True)
        manifest["preview"] = _make_preview(
            args.file, out_dir, anchor, cut, duration,
            probe["has_video"], args.preview_seconds, args.overwrite,
            video_duration=probe["video_duration"])
        for failure in manifest["preview"]["failures"]:
            print(f"  preview failure: {failure}", file=sys.stderr)

    exit_code = 0
    if args.apply_trim:
        print(f"Writing trimmed file (stream copy): {trim_out}",
              flush=True)
        trim_out.parent.mkdir(parents=True, exist_ok=True)
        ok, err = _run_ffmpeg(trim_argv, timeout=int(max(900, duration)))
        if not ok or not trim_out.is_file():
            print(f"ERROR: trim failed: {err}", file=sys.stderr)
            try:
                trim_out.unlink(missing_ok=True)
            except OSError:
                pass
            exit_code = 1
        else:
            try:
                result = _probe_summary(trim_out)
            except RuntimeError as exc:
                print(f"ERROR: trimmed file did not probe: {exc}",
                      file=sys.stderr)
                return 1
            manifest["trim_result"] = {
                "file": str(trim_out),
                "size_mb": round(trim_out.stat().st_size / (1024 ** 2), 2),
                "duration_s": round(result["duration"] or 0, 3),
                "stream_count": result["stream_count"],
            }
            print(f"  wrote {trim_out} "
                  f"({manifest['trim_result']['size_mb']} MB, "
                  f"duration {fmt_hms(result['duration'] or 0)}, "
                  f"{result['stream_count']} streams; "
                  f"source had {probe['stream_count']})")
            if result["duration"] and result["duration"] > cut + 15:
                print("  warning: trimmed duration runs >15s past "
                      "the cut (stream-copy packet boundaries); "
                      "check the tail before replacing anything.",
                      file=sys.stderr)

    (out_dir / "proposal.md").write_text(
        _proposal_md(manifest), encoding="utf-8")
    (out_dir / "padding_preview_manifest.json").write_text(
        json.dumps(manifest, indent=2) + "\n", encoding="utf-8")
    print(f"  proposal: {out_dir / 'proposal.md'}")
    if cut is not None and not args.apply_trim:
        print(f"  go ahead with: {manifest['apply_command']}")
    return exit_code


if __name__ == "__main__":
    sys.exit(main())
