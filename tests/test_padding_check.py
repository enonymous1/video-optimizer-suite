"""Trailing padding / long black & silence run tests (no pytest needed).

    python tests/test_padding_check.py

Covers the --padding-check addition (v2.8.0): parsing blackdetect /
silencedetect output, trailing vs longest aggregation, flag tokens
(overlap takes precedence, a longest run that is the trailing run
is not flagged twice, unknown columns add no token), and real
synthetic files -- padded (black+silent tail), credits-like (black
tail, audio continues), silent tail (picture continues), normal,
and no-audio -- plus CLI validation (knobs without the flag and
detect > min are clean exit 2) and an end-to-end CLI scan whose
summary carries the padding section.

Requires ffmpeg/ffprobe on PATH for the integration half; the
unit half runs without them. Synthetic solid-colour files only,
never a real library file.
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
_ROOT = Path(__file__).resolve().parent.parent
os.environ["PYTHONPATH"] = (str(_ROOT) + os.pathsep
                              + os.environ.get("PYTHONPATH", ""))

from video_optimizer.video_optimizer_scan import (
    _fmt_run_seconds,
    aggregate_padding,
    compute_bloat_flags,
    detect_padding,
    extract_row,
    parse_ffmpeg_stats_time,
    parse_padding_runs,
)
from video_optimizer.video_optimizer_scan import (
    main as scan_main,
)

PAD_OPTS = {"flag_seconds": 5.0, "detect_seconds": 5.0, "silence_db": -50.0}
PAD_OPTS_DEFAULT_FLAG = {"flag_seconds": 30.0, "detect_seconds": 5.0,
                         "silence_db": -50.0}


def _make(path: Path, video_segments: list[tuple[str, int]],
          audio_segments: list[tuple[str, int]] | None) -> None:
    """Synthetic file from (colour, seconds) / (tone|silence, seconds)."""
    cmd = ["ffmpeg", "-y", "-v", "error"]
    for colour, dur in video_segments:
        cmd += ["-f", "lavfi", "-i",
                f"color=c={colour}:s=320x240:d={dur}:r=30"]
    audio_inputs: list[int] = []
    if audio_segments:
        for kind, dur in audio_segments:
            idx = len(video_segments) + len(audio_inputs)
            audio_inputs.append(idx)
            if kind == "tone":
                cmd += ["-f", "lavfi", "-i",
                        f"sine=frequency=440:duration={dur}"]
            else:
                cmd += ["-f", "lavfi", "-i", "anullsrc=r=48000:cl=stereo"]
    v_labels = "".join(f"[{i}:v]" for i in range(len(video_segments)))
    filt = f"{v_labels}concat=n={len(video_segments)}:v=1:a=0[v]"
    maps = ["-map", "[v]"]
    if audio_segments:
        a_labels = []
        for n, (idx, (_kind, dur)) in enumerate(
                zip(audio_inputs, audio_segments)):
            filt += f";[{idx}:a]atrim=0:{dur}[a{n}]"
            a_labels.append(f"[a{n}]")
        filt += (f";{''.join(a_labels)}"
                 f"concat=n={len(audio_segments)}:v=0:a=1[a]")
        maps += ["-map", "[a]"]
    cmd += ["-filter_complex", filt, *maps,
            "-c:v", "libx264", "-pix_fmt", "yuv420p"]
    if audio_segments:
        cmd += ["-c:a", "aac"]
    cmd += ["-shortest", str(path)]
    subprocess.run(cmd, capture_output=True, check=True)


def main() -> int:
    failures: list[str] = []

    def check(name: str, cond: bool, detail: str = "") -> None:
        print(("PASS " if cond else "FAIL ") + name + (f" -- {detail}" if detail and not cond else ""))
        if not cond:
            failures.append(name)

    # ---- unit: parse + aggregate -------------------------------------
    err = ("[Parsed_silencedetect_0 @ 0x1] silence_start: 5\n"
           "[Parsed_silencedetect_0 @ 0x1] silence_end: 15.000091 | "
           "silence_duration: 10.000091\n"
           "[Parsed_blackdetect_1 @ 0x2] black_start:5 "
           "black_end:14.966667 black_duration:9.966667\n")
    black, silence = parse_padding_runs(err, 15.0)
    check("parse black + silence runs, ends clamped to duration",
          black == [(5.0, 14.966667)] and silence == [(5.0, 15.0)],
          f"{black} {silence}")
    agg = aggregate_padding(black, silence, 15.0)
    check("aggregate trailing overlap + last content",
          agg["Trailing_Black_Seconds"] == 10.0
          and agg["Trailing_Silence_Seconds"] == 10.0
          and agg["Trailing_Black_Silence_Seconds"] == 10.0
          and agg["Last_Content_Seconds"] == 5.0, str(agg))
    _b, open_silence = parse_padding_runs("silence_start: 100\n", 130.0)
    check("open-ended silence closes at EOF",
          open_silence == [(100.0, 130.0)], str(open_silence))
    agg = aggregate_padding([(10.0, 70.0)], [(20.0, 50.0)], 120.0)
    check("mid-movie longest runs, no trailing",
          agg["Trailing_Black_Seconds"] == 0.0
          and agg["Longest_Black_Seconds"] == 60.0
          and agg["Longest_Black_Start_Seconds"] == 10.0
          and agg["Longest_Silence_Seconds"] == 30.0
          and agg["Last_Content_Seconds"] == 120.0, str(agg))
    agg = aggregate_padding([], [], 90.0)
    check("no runs is checked-zero, not unknown",
          agg["Trailing_Black_Seconds"] == 0.0
          and agg["Longest_Silence_Seconds"] == 0.0
          and agg["Last_Content_Seconds"] == 90.0, str(agg))
    agg = aggregate_padding([(80.0, 99.9)], [], 100.0, has_audio=False)
    check("no-audio file: silence unknown, black trailing kept",
          agg["Trailing_Black_Seconds"] == 20.0
          and agg["Trailing_Silence_Seconds"] is None
          and agg["Trailing_Black_Silence_Seconds"] is None, str(agg))

    # ---- unit: flag tokens --------------------------------------------
    row = {"Duration_Seconds": 900.0, "Trailing_Black_Seconds": 750.0,
           "Trailing_Silence_Seconds": 750.0,
           "Trailing_Black_Silence_Seconds": 750.0,
           "Longest_Black_Seconds": 750.0,
           "Longest_Black_Start_Seconds": 150.0,
           "Longest_Silence_Seconds": 750.0,
           "Longest_Silence_Start_Seconds": 150.0}
    flags = compute_bloat_flags(row, [], padding_flag_seconds=30.0)
    check("overlap flag takes precedence, no duplicate long tokens",
          flags == ["trailing-padding:12m30s"], str(flags))
    row = {"Duration_Seconds": 120.0, "Trailing_Black_Seconds": 0.0,
           "Trailing_Silence_Seconds": 0.0,
           "Trailing_Black_Silence_Seconds": 0.0,
           "Longest_Black_Seconds": 60.0,
           "Longest_Black_Start_Seconds": 10.0,
           "Longest_Silence_Seconds": 0.0,
           "Longest_Silence_Start_Seconds": None}
    flags = compute_bloat_flags(row, [], padding_flag_seconds=30.0)
    check("mid-movie long black run flagged with start",
          flags == ["long-black-run:1m00s@10s"], str(flags))
    flags = compute_bloat_flags({"Duration_Seconds": 120.0}, [])
    check("unknown padding columns add no token", flags == [], str(flags))
    check("run-second formatting",
          _fmt_run_seconds(45) == "45s"
          and _fmt_run_seconds(750) == "12m30s"
          and _fmt_run_seconds(3661) == "1h01m01s")

    if shutil.which("ffmpeg") is None or shutil.which("ffprobe") is None:
        print("SKIP: ffmpeg/ffprobe not on PATH (integration half)")
        print(f"\n{len(failures)} failure(s)" if failures
              else "\nAll padding-check unit checks passed.")
        return 1 if failures else 0

    # ---- integration: synthetic files ----------------------------------
    with tempfile.TemporaryDirectory() as td:
        root = Path(td)
        padded = root / "padded.mp4"
        credits = root / "credits.mp4"
        silent_tail = root / "silent_tail.mp4"
        normal = root / "normal.mp4"
        no_audio = root / "no_audio.mp4"
        _make(padded, [("white", 5), ("black", 10)],
              [("tone", 5), ("silence", 10)])
        _make(credits, [("white", 5), ("black", 10)], [("tone", 15)])
        _make(silent_tail, [("white", 15)],
              [("tone", 5), ("silence", 10)])
        _make(normal, [("white", 8)], [("tone", 8)])
        _make(no_audio, [("white", 5), ("black", 10)], None)

        row = extract_row(padded, padding_opts=PAD_OPTS)
        check("padded file: trailing overlap ~10s, last content ~5s",
              9 <= (row["Trailing_Black_Silence_Seconds"] or 0) <= 11
              and 4 <= (row["Last_Content_Seconds"] or 0) <= 6,
              str({k: row[k] for k in row if "Trailing" in k}))
        check("padded file: trailing-padding token at 5s threshold",
              "trailing-padding:" in (row["Bloat_Flags"] or ""),
              str(row["Bloat_Flags"]))
        row = extract_row(padded, padding_opts=PAD_OPTS_DEFAULT_FLAG)
        check("padded file: columns populated, no token at 30s threshold",
              (row["Trailing_Black_Silence_Seconds"] or 0) >= 9
              and "trailing-padding" not in (row["Bloat_Flags"] or ""),
              str(row["Bloat_Flags"]))
        row = extract_row(credits, padding_opts=PAD_OPTS)
        check("credits-like: trailing black only, overlap zero",
              (row["Trailing_Black_Seconds"] or 0) >= 9
              and row["Trailing_Silence_Seconds"] == 0.0
              and row["Trailing_Black_Silence_Seconds"] == 0.0
              and "trailing-black:" in (row["Bloat_Flags"] or ""),
              str(row["Bloat_Flags"]))
        row = extract_row(silent_tail, padding_opts=PAD_OPTS)
        check("silent tail: trailing silence only",
              (row["Trailing_Silence_Seconds"] or 0) >= 9
              and row["Trailing_Black_Seconds"] == 0.0
              and "trailing-silence:" in (row["Bloat_Flags"] or ""),
              str(row["Bloat_Flags"]))
        row = extract_row(normal, padding_opts=PAD_OPTS)
        check("normal file: checked-zero, no padding token",
              row["Trailing_Black_Seconds"] == 0.0
              and row["Trailing_Silence_Seconds"] == 0.0
              and "trailing-" not in (row["Bloat_Flags"] or ""),
              str(row["Bloat_Flags"]))
        row = extract_row(padded)
        check("flag off: padding columns unknown, not zero",
              row["Trailing_Black_Seconds"] is None
              and row["Longest_Silence_Seconds"] is None
              and row["Last_Content_Seconds"] is None)
        row = extract_row(no_audio, padding_opts=PAD_OPTS)
        check("no-audio file: black trailing, silence unknown",
              (row["Trailing_Black_Seconds"] or 0) >= 9
              and row["Trailing_Silence_Seconds"] is None
              and "trailing-black:" in (row["Bloat_Flags"] or ""),
              str(row["Bloat_Flags"]))

        # ---- CLI validation + end-to-end --------------------------------
        check("knobs without --padding-check exit 2",
              scan_main(["--file", str(padded),
                         "--padding-min-seconds", "5",
                         "--out-dir", str(root / "r1")]) == 2)
        check("detect > min exit 2",
              scan_main(["--file", str(padded), "--padding-check",
                         "--padding-min-seconds", "5",
                         "--padding-detect-seconds", "10",
                         "--out-dir", str(root / "r2")]) == 2)
        reports = root / "reports"
        rc = scan_main(["--file", str(padded), "--padding-check",
                        "--padding-min-seconds", "5",
                        "--out-dir", str(reports)])
        check("CLI padding scan exits 0", rc == 0, f"rc={rc}")
        rows = json.loads((reports / "video_optimization_report.json")
                          .read_text(encoding="utf-8"))
        summary = (reports / "video_optimization_report_summary.md") \
            .read_text(encoding="utf-8")
        check("CLI report + summary carry the padding verdict",
              "trailing-padding:" in (rows[0]["Bloat_Flags"] or "")
              and "Trailing padding" in summary
              and "padded.mp4" in summary)

        # Progress callback (v2.9.2): a feature-film decode takes
        # minutes, so callers get fractions instead of silence.
        check("stats time parses, non-stats line does not",
              parse_ffmpeg_stats_time(
                  "frame= 100 time=01:02:03.50 bitrate=1k") == 3723.5
              and parse_ffmpeg_stats_time("black_start:5") is None)
        seen: list[float] = []
        pad = detect_padding(padded, 15.0, True, True,
                             detect_seconds=5.0, progress=seen.append)
        check("progress callback fires with fractions in [0, 1]",
              pad is not None
              and pad["Trailing_Black_Silence_Seconds"] == 10.0
              and seen and all(0.0 <= f <= 1.0 for f in seen)
              and seen[-1] >= 0.9,
              f"pad={pad} seen={seen}")

    print(f"\n{len(failures)} failure(s)" if failures
          else "\nAll padding-check checks passed.")
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
