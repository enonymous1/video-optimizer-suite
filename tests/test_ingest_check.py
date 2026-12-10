#!/usr/bin/env python3
"""Ingest check: verdicts, naming, staging-vs-library dupes."""
import json
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from video_optimizer.ingest_check import main, naming_ok, verdict_for

failures = []


def check(name, cond, detail=""):
    print(("PASS " if cond else "FAIL ") + name
          + (f" -- {detail}" if detail and not cond else ""))
    if not cond:
        failures.append(name)


def make_video(path, source):
    subprocess.run(
        ["ffmpeg", "-y", "-v", "error", "-f", "lavfi", "-i",
         f"{source}=size=320x240:rate=10:duration=12",
         "-c:v", "libx264", "-pix_fmt", "yuv420p", str(path)],
        check=True, capture_output=True)


def main_test():
    check("canonical episode name",
          naming_ok("Show (2020) - S01E02 - Pilot.mkv"))
    check("scene name not canonical",
          not naming_ok("show.s01e02.1080p.web.mkv"))
    check("canonical movie name", naming_ok("Movie (2020).mkv"))
    check("bare movie name not canonical",
          not naming_ok("Movie.mkv"))

    clean = {"Filename": "Show (2020) - S01E02 - Pilot.mkv",
             "Subtitle_Stream_Count": 1,
             "Optimization_Candidate": "Low Priority"}
    check("clean row OK", verdict_for(clean, [])[0] == "OK")
    check("dupe blocks",
          verdict_for(clean, ["D:/lib/other.mkv"])[0] == "BLOCK")
    check("probe error blocks",
          verdict_for({"Error": "boom"}, [])[0] == "BLOCK")
    high = dict(clean, Optimization_Candidate="High Priority",
                Candidate_Reason="h264 9 Mbps")
    check("high candidate reviews",
          verdict_for(high, [])[0] == "REVIEW")
    nosub = dict(clean, Subtitle_Stream_Count=0)
    check("no subtitles reviews",
          verdict_for(nosub, [])[0] == "REVIEW")

    if not shutil.which("ffmpeg"):
        print("SKIP integration: ffmpeg not on PATH")
        return 1 if failures else 0

    with tempfile.TemporaryDirectory() as td:
        root = Path(td)
        staging = root / "staging"
        library = root / "library" / "Show (2020)" / "Season 01"
        staging.mkdir()
        library.mkdir(parents=True)
        make_video(library / "Show (2020) - S01E01 - Pilot.mkv",
                   "testsrc2")
        # Same content, different numbering/name: must BLOCK.
        shutil.copy(library / "Show (2020) - S01E01 - Pilot.mkv",
                    staging / "Show (2020) - S01E01 - Pilot WEB.mkv")
        # New episode, different content: must not BLOCK.
        make_video(staging / "Show (2020) - S01E02 - Second.mkv",
                   "smptebars")
        out = root / "out"
        code = main(["--dir", str(staging),
                     "--library", str(root / "library"),
                     "--out-dir", str(out), "--no-cropdetect"])
        check("exit 1 on BLOCK", code == 1, f"code={code}")
        results = json.loads(
            (out / "ingest_report.json").read_text(encoding="utf-8"))
        by_name = {Path(r["path"]).name: r for r in results}
        check("library dupe blocked",
              by_name["Show (2020) - S01E01 - Pilot WEB.mkv"]
              ["verdict"] == "BLOCK")
        check("new episode not blocked",
              by_name["Show (2020) - S01E02 - Second.mkv"]
              ["verdict"] != "BLOCK")
        check("report written", (out / "ingest_report.md").is_file())

        clean_dir = root / "clean"
        clean_dir.mkdir()
        make_video(clean_dir / "Show (2020) - S01E03 - Third.mkv",
                   "testsrc")
        code = main(["--dir", str(clean_dir),
                     "--library", str(root / "library"),
                     "--out-dir", str(root / "out2"),
                     "--no-cropdetect"])
        check("exit 0 when nothing blocked", code == 0,
              f"code={code}")
        check("missing staging exits 2",
              main(["--dir", str(root / "nope")]) == 2)

    print(f"{'FAILURES: ' + ', '.join(failures) if failures else 'ALL PASS'}")
    return 1 if failures else 0


if __name__ == "__main__":
    raise SystemExit(main_test())
