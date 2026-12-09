#!/usr/bin/env python3
"""Track-savings columns: English-only audio/subtitle estimates."""
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from video_optimizer.video_optimizer_scan import (  # noqa: E402
    extract_row, track_savings,
)

failures = []


def check(name, cond, detail=""):
    print(("PASS " if cond else "FAIL ") + name
          + (f" -- {detail}" if detail and not cond else ""))
    if not cond:
        failures.append(name)


def stream(kind, lang=None, bit_rate=None, nbytes=None):
    s = {"codec_type": kind, "tags": {}}
    if lang:
        s["tags"]["language"] = lang
    if bit_rate:
        s["bit_rate"] = str(bit_rate)
    if nbytes:
        s["tags"]["NUMBER_OF_BYTES"] = str(nbytes)
    return s


def main():
    # 320 kbps Spanish audio over 1260s = 50.4 MB.
    out = track_savings([
        stream("audio", "eng", 320000),
        stream("audio", "spa", 320000),
        stream("subtitle", "eng", nbytes=40000),
        stream("subtitle", "spa", nbytes=38000),
        stream("subtitle", "fre", nbytes=41000),
    ], 1260)
    check("non-English audio tracks counted",
          out["NonEnglish_Audio_Tracks"] == 1)
    check("non-English audio savings from bitrate",
          out["NonEnglish_Audio_Savings_MB"] == 50.4, str(out))
    check("subtitle total from NUMBER_OF_BYTES",
          out["Subtitle_Est_MB"] == 0.12, str(out))
    check("non-English subtitle savings",
          out["NonEnglish_Subtitle_Savings_MB"] == 0.08, str(out))

    out = track_savings([stream("audio", "eng", 320000)], 1260)
    check("English-only file saves 0.0, not unknown",
          out["NonEnglish_Audio_Savings_MB"] == 0.0
          and out["Subtitle_Est_MB"] == 0.0, str(out))

    out = track_savings([
        stream("audio", None, 320000),
        stream("audio", "und", 320000),
        stream("subtitle", "spa"),
    ], 1260)
    check("untagged/und audio never counted removable",
          out["NonEnglish_Audio_Tracks"] == 0
          and out["NonEnglish_Audio_Savings_MB"] == 0.0, str(out))
    check("unmeasurable subtitle savings stay unknown",
          out["NonEnglish_Subtitle_Savings_MB"] is None
          and out["Subtitle_Est_MB"] is None, str(out))

    if shutil.which("ffmpeg"):
        with tempfile.TemporaryDirectory() as td:
            srt = Path(td) / "sub.srt"
            srt.write_text("1\n00:00:00,000 --> 00:00:02,000\nHello\n",
                           encoding="utf-8")
            mkv = Path(td) / "ep.mkv"
            subprocess.run(
                ["ffmpeg", "-y", "-v", "error",
                 "-f", "lavfi", "-i", "testsrc2=size=320x240:rate=10:duration=4",
                 "-f", "lavfi", "-i", "sine=frequency=440:duration=4",
                 "-f", "lavfi", "-i", "sine=frequency=660:duration=4",
                 "-i", str(srt), "-i", str(srt),
                 "-map", "0:v", "-map", "1:a", "-map", "2:a",
                 "-map", "3:s", "-map", "4:s",
                 "-metadata:s:a:0", "language=eng",
                 "-metadata:s:a:1", "language=spa",
                 "-metadata:s:s:0", "language=eng",
                 "-metadata:s:s:1", "language=spa",
                 "-c:v", "libx264", "-c:a", "aac", "-b:a", "128k",
                 "-c:s", "srt", str(mkv)],
                check=True, capture_output=True)
            row = extract_row(mkv)
            check("integration: Spanish audio counted",
                  row["NonEnglish_Audio_Tracks"] == 1, str(row))
            check("integration: audio savings estimated",
                  row["NonEnglish_Audio_Savings_MB"] is not None
                  and row["NonEnglish_Audio_Savings_MB"] > 0, str(row))
            check("integration: subtitle columns present",
                  "Subtitle_Est_MB" in row
                  and "NonEnglish_Subtitle_Savings_MB" in row)

    print(f"\n{len(failures)} failure(s)" if failures
          else "\nAll track-savings checks passed.")
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
