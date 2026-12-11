#!/usr/bin/env python3
"""Regression: embedded cover art must not break encodes.

    python tests/test_cover_art.py

Anime releases (e.g. Jujutsu Kaisen EMBER/TTGA) carry cover.jpg
as a second video stream (mjpeg) plus font attachments. The old
"-map 0" + "-c:v libx265" applied x265 to the cover stream too
and ffmpeg failed instantly with "Invalid argument" -- in both
crf-test and the converter. Encodes now map 0:v:0 / 0:a? / 0:s? /
0:t? explicitly. Skips (exit 0) when ffmpeg/ffprobe are absent.
"""
from __future__ import annotations

import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from video_optimizer import crf_test


def _make_cover_art_mkv(path: Path) -> None:
    cover = path.parent / "cover.jpg"
    subprocess.run(
        ["ffmpeg", "-hide_banner", "-loglevel", "error", "-y",
         "-f", "lavfi", "-i", "color=red:size=400x596",
         "-frames:v", "1", str(cover)], check=True)
    font = path.parent / "font.ttf"
    font.write_bytes(b"not a real font")
    subprocess.run(
        ["ffmpeg", "-hide_banner", "-loglevel", "error", "-y",
         "-f", "lavfi", "-i", "testsrc2=duration=15:size=320x240:rate=10",
         "-f", "lavfi", "-i", "sine=duration=15",
         "-i", str(cover),
         "-map", "0:v", "-map", "1:a", "-map", "2:v",
         "-c:v:0", "libx264", "-g", "10", "-c:a", "aac",
         "-c:v:1", "mjpeg",
         "-disposition:v:1", "attached_pic",
         "-attach", str(font),
         "-metadata:s:t", "mimetype=font/ttf",
         "-t", "15", str(path)], check=True)


def main_test() -> int:
    if not shutil.which("ffmpeg") or not shutil.which("ffprobe"):
        print("SKIP: ffmpeg/ffprobe not on PATH")
        return 0
    failures: list[str] = []

    def check(name: str, ok: bool, detail: str = "") -> None:
        print(f"{'PASS' if ok else 'FAIL'}: {name}"
              + (f" ({detail})" if detail and not ok else ""))
        if not ok:
            failures.append(name)

    with tempfile.TemporaryDirectory() as td:
        root = Path(td)
        src = root / "anime.mkv"
        _make_cover_art_mkv(src)
        out = root / "crf"
        rc = crf_test.main(["--input", str(src), "--out-dir", str(out),
                            "--start", "0", "--duration", "12",
                            "--crfs", "28", "--preset", "ultrafast",
                            "--no-stills"])
        check("crf-test exit 0 with cover art", rc == 0, f"rc={rc}")
        encoded = out / "crf28.mkv"
        check("encoded clip written",
              encoded.is_file() and encoded.stat().st_size > 0)
        if encoded.is_file():
            probe = subprocess.run(
                ["ffprobe", "-v", "error", "-show_entries",
                 "stream=codec_type,codec_name", "-of", "csv",
                 str(encoded)],
                capture_output=True, text=True, check=True)
            # Exactly one video stream (HEVC; cover dropped),
            # audio kept, font attachment kept.
            check("one HEVC video stream",
                  probe.stdout.count("video") == 1
                  and "hevc" in probe.stdout, probe.stdout)
            check("audio kept", "audio" in probe.stdout)
            check("font attachment kept",
                  "attachment" in probe.stdout)

    print(f"{'FAILURES: ' + ', '.join(failures) if failures else 'ALL PASS'}")
    return 1 if failures else 0


if __name__ == "__main__":
    raise SystemExit(main_test())
